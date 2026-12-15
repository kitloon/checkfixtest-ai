"""Deliver new local reports to the project's selected outbound connection."""
import hashlib
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
from typing import Literal, Optional
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from . import auth, browser_config, db

router = APIRouter()
SECRET_FIELDS = ("trello_key", "trello_token", "webhook_token")
TRELLO_CARDS = "https://api.trello.com/1/cards"
TRELLO_ID = re.compile(r"[a-fA-F0-9]{24}")
TRELLO_LABELS = ("trello_board_id", "trello_board_name", "trello_list_name")
_stop = threading.Event()
_worker = None


class DeliverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    version: int = Field(default=1, ge=1)
    mode: Literal["off", "trello", "webhook"]
    trello_list_id: Optional[str] = Field(default=None, max_length=64)
    trello_board_id: Optional[str] = Field(default=None, max_length=24)
    trello_board_name: Optional[str] = Field(default=None, max_length=16384)
    trello_list_name: Optional[str] = Field(default=None, max_length=16384)
    webhook_url: Optional[str] = Field(default=None, max_length=2048)
    trello_key: Optional[SecretStr] = None
    trello_token: Optional[SecretStr] = None
    webhook_token: Optional[SecretStr] = None
    clear_trello_key: bool = False
    clear_trello_token: bool = False
    clear_webhook_token: bool = False


def init_schema(con):
    con.executescript("""CREATE TABLE IF NOT EXISTS report_delivery_settings(
        project_id INTEGER PRIMARY KEY REFERENCES project(id), version INTEGER NOT NULL,
        mode TEXT NOT NULL, trello_list_id TEXT NOT NULL, webhook_url TEXT NOT NULL,
        trello_key BLOB, trello_token BLOB, webhook_token BLOB);
        CREATE TABLE IF NOT EXISTS report_deliveries(
        id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES project(id),
        feedback_id INTEGER UNIQUE NOT NULL REFERENCES feedback(id), mode TEXT NOT NULL,
        destination TEXT NOT NULL, status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
        retryable INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS delivery_pending ON report_deliveries(status,id);
        CREATE INDEX IF NOT EXISTS delivery_by_project ON report_deliveries(project_id,id);
    """)
    columns = {row[1] for row in con.execute("PRAGMA table_info(report_delivery_settings)")}
    for column in TRELLO_LABELS:
        if column not in columns:
            con.execute(f"ALTER TABLE report_delivery_settings ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")


def _settings(con, pid):
    row = con.execute("SELECT * FROM report_delivery_settings WHERE project_id=?", (pid,)).fetchone()
    if row:
        return dict(row)
    return dict(mode="off", version=1, trello_list_id="", webhook_url="", **dict.fromkeys(TRELLO_LABELS, ""),
                **dict.fromkeys(SECRET_FIELDS))


def _destination(cfg):
    target = cfg["trello_list_id"] if cfg["mode"] == "trello" else cfg["webhook_url"]
    material = target if isinstance(target, bytes) else target.encode()
    return hashlib.sha256(cfg["mode"].encode() + b":" + material).hexdigest()


def _webhook_url(cfg):
    stored = cfg["webhook_url"]
    if isinstance(stored, bytes):
        return _secret(cfg, "webhook_url")
    return stored


def public_settings(con, pid):
    cfg = _settings(con, pid)
    recent = con.execute("""SELECT d.id,d.feedback_id,f.ticket_id,d.mode,d.status,d.error,
        d.retryable, d.destination, d.updated_at FROM report_deliveries d JOIN feedback f ON f.id=d.feedback_id
        WHERE d.project_id=? ORDER BY d.id DESC LIMIT 10""", (pid,))
    deliveries = []
    for row in recent:
        item = dict(row)
        destination = item.pop("destination")
        item["retryable"] = bool(item["retryable"] and destination == _destination(cfg))
        deliveries.append(item)
    try:
        url = _webhook_url(cfg)
    except DeliveryFailure:
        url = ""
    return {**{key: cfg[key] for key in ("mode","version","trello_list_id", *TRELLO_LABELS)}, "webhook_url": url,
            **{"has_" + key: bool(cfg[key]) for key in SECRET_FIELDS}, "recent": deliveries}


def _public_ip(value):
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return _public_ip(str(ip.ipv4_mapped))
        # Only native globally routed unicast. Excludes NAT64, multicast and local ranges.
        if ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo:
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _parse_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme != "https" or not host or parts.username is not None or parts.password is not None
                or parts.fragment or parts.query or not url.isascii() or "\\" in url
                or any(ord(c) < 33 or ord(c) == 127 for c in url) or "%" in host or parts.port == 0):
            raise ValueError()
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if (literal is not None and not _public_ip(str(literal))) or host.rstrip(".").lower().endswith((".localhost", ".local", ".internal")) or host.rstrip(".").lower() == "localhost":
            raise ValueError()
        return parts
    except ValueError:
        raise HTTPException(422, "Enter a public HTTPS endpoint without credentials, query parameters or a fragment.") from None


def save_settings(con, pid, data):
    try:
        form = DeliverySettings.model_validate(data)
    except ValidationError:
        raise HTTPException(422, "Invalid report connection settings.") from None
    previous = _settings(con, pid)
    if form.version != previous["version"]:
        raise HTTPException(409, "Report connection changed. Reload its settings.")
    cfg = previous.copy()
    cfg["mode"] = form.mode
    if form.trello_list_id is not None:
        cfg["trello_list_id"] = form.trello_list_id.strip()
    if cfg["trello_list_id"] and not TRELLO_ID.fullmatch(cfg["trello_list_id"]):
        raise HTTPException(422, "Enter the 24-character Trello list ID.")
    if cfg["trello_list_id"] != previous["trello_list_id"]:
        cfg.update(dict.fromkeys(TRELLO_LABELS, ""))
    for field in TRELLO_LABELS:
        value = getattr(form, field)
        if value is not None:
            cfg[field] = value.strip()
    if cfg["trello_board_id"] and not TRELLO_ID.fullmatch(cfg["trello_board_id"]):
        raise HTTPException(422, "Choose a valid Trello board.")
    if form.webhook_url is not None:
        url = form.webhook_url.strip()
        if url:
            _parse_url(url)
        try:
            prior_url = _webhook_url(previous)
        except DeliveryFailure:
            prior_url = None
        if url != prior_url:
            if (previous["webhook_token"] and not form.clear_webhook_token and
                    not (form.webhook_token and form.webhook_token.get_secret_value().strip())):
                raise HTTPException(422, "Re-enter or remove the bearer token when changing the webhook destination.")
            cfg["webhook_url"] = browser_config._fernet(create=True).encrypt(url.encode()) if url else ""
    for key in SECRET_FIELDS:
        value = getattr(form, key)
        value = value.get_secret_value().strip() if value else ""
        clear = getattr(form, "clear_" + key)
        if value and (clear or not _valid_credential(value)):
            raise HTTPException(422, "Enter a valid connection credential or choose to remove it.")
        if clear:
            cfg[key] = None
        elif value:
            cfg[key] = browser_config._fernet(create=True).encrypt(value.encode())
    if cfg["mode"] == "trello" and not all(cfg[k] for k in ("trello_list_id","trello_key","trello_token")):
        raise HTTPException(422, "Trello needs a list ID, API key and write-enabled user token.")
    if cfg["mode"] == "webhook" and not cfg["webhook_url"]:
        raise HTTPException(422, "Enter the webhook endpoint before enabling delivery.")
    if cfg != previous:
        con.execute("""INSERT INTO report_delivery_settings
            (project_id,version,mode,trello_list_id,webhook_url,trello_key,trello_token,webhook_token,
             trello_board_id,trello_board_name,trello_list_name)
            VALUES(:project_id,:version,:mode,:trello_list_id,:webhook_url,:trello_key,:trello_token,:webhook_token,
                   :trello_board_id,:trello_board_name,:trello_list_name)
            ON CONFLICT(project_id) DO UPDATE SET version=excluded.version,mode=excluded.mode,
            trello_list_id=excluded.trello_list_id,webhook_url=excluded.webhook_url,trello_key=excluded.trello_key,
            trello_token=excluded.trello_token,webhook_token=excluded.webhook_token,
            trello_board_id=excluded.trello_board_id,trello_board_name=excluded.trello_board_name,
            trello_list_name=excluded.trello_list_name""",
            {**cfg, "project_id": pid, "version": form.version + 1})
        if cfg["mode"] == "off" or _destination(cfg) != _destination(previous):
            con.execute("""UPDATE report_deliveries SET status='cancelled',error='Destination changed before delivery.',
                updated_at=? WHERE project_id=? AND status='queued'""", (db.now(),pid))
    return public_settings(con, pid)


def enqueue(con, pid, fid):
    cfg = _settings(con, pid)
    if cfg["mode"] != "off":
        con.execute("""INSERT INTO report_deliveries(project_id,feedback_id,mode,destination,status,updated_at)
            SELECT project_id,id,?,?,'queued',? FROM feedback WHERE id=? AND project_id=?
            ON CONFLICT(feedback_id) DO NOTHING""", (cfg["mode"], _destination(cfg), db.now(), fid, pid))


@router.post("/api/report-deliveries/{delivery_id}/retry")
def retry(delivery_id: int, user=Depends(auth.admin)):
    pid = db.project_id()
    with auth.project_write(user, ("admin",)) as con:
        row = con.execute("SELECT * FROM report_deliveries WHERE project_id=? AND id=?", (pid,delivery_id)).fetchone()
        if not row:
            raise HTTPException(404, "Delivery not found.")
        cfg = _settings(con, pid)
        if row["status"] != "failed" or not row["retryable"] or row["destination"] != _destination(cfg):
            raise HTTPException(409, "This delivery cannot be retried for the current destination.")
        con.execute("UPDATE report_deliveries SET status='queued',error='',retryable=0,updated_at=? WHERE id=?",
                    (db.now(), delivery_id))
    return {"status": "queued"}


class DeliveryFailure(Exception):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def _send(url, headers, payload):
    """Validate the resolved IP and use that exact socket for the TLS connection."""
    parts = _parse_url(url)
    port = parts.port or 443
    host = parts.hostname
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not addresses or not all(_public_ip(info[4][0]) for info in addresses):
            raise DeliveryFailure("The endpoint must resolve to a public address.", True)
        family, socktype, protocol, _, address = addresses[0]
        context = ssl.create_default_context()
        with socket.socket(family, socktype, protocol) as sock:
            sock.settimeout(8)
            sock.connect(address)
            with context.wrap_socket(sock, server_hostname=host) as secured:
                connection = http.client.HTTPSConnection(host, port, timeout=8, context=context)
                connection.sock = secured
                try:
                    connection.request("POST", parts.path or "/", json.dumps(payload).encode(), headers)
                    return connection.getresponse().status
                except (OSError, http.client.HTTPException):
                    raise DeliveryFailure("Delivery outcome unknown. Check the destination before taking action.") from None
                finally:
                    connection.close()
    except OSError:
        raise DeliveryFailure("Could not connect to the HTTPS endpoint.", True) from None


def _secret(cfg, name):
    if not cfg[name]:
        return ""
    try:
        return browser_config._fernet().decrypt(cfg[name]).decode()
    except (InvalidToken, ValueError, HTTPException):
        raise DeliveryFailure("Connection credentials could not be read. Restore or replace them.", True) from None


def _valid_credential(value):
    return len(value) <= 8192 and re.fullmatch(r'[!-~]+', value) and '"' not in value and "\\" not in value


@router.post("/api/report-connections/credentials/{name}/reveal")
def reveal_credential(name: Literal["trello_key", "trello_token", "webhook_token"], request: Request,
                      user=Depends(auth.session_user)):
    if "project_id" not in request.query_params and "x-project-id" not in request.headers:
        raise HTTPException(400, "Select a project to view its saved credential.")
    pid = db.project_id()
    with db.reading() as con:
        con.execute("BEGIN")
        if auth.role_for(con, user["id"], pid) != "admin":
            raise HTTPException(403, "Project administrator access required.")
        try:
            value = _secret(_settings(con, pid), name)
        except DeliveryFailure as error:
            raise HTTPException(503, str(error)) from None
    if not value:
        raise HTTPException(404, "No credential is saved for this connection.")
    return {"value": value}


def _trello_auth(key, token):
    return f'OAuth oauth_consumer_key="{key}", oauth_token="{token}"'


class TrelloLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    new_project: bool = False
    board_id: Optional[str] = Field(default=None, pattern=r"^[a-fA-F0-9]{24}$")
    list_id: Optional[str] = Field(default=None, pattern=r"^[a-fA-F0-9]{24}$")
    trello_key: Optional[SecretStr] = None
    trello_token: Optional[SecretStr] = None


async def lookup_request(request: Request):
    body = await request.body()
    if len(body) > 32 * 1024:
        raise HTTPException(413, "Trello connection details are too large.")
    try:
        return TrelloLookup.model_validate_json(body)
    except ValidationError:
        # FastAPI's default validation may include the supplied secret.
        raise HTTPException(422, "Invalid Trello connection details.") from None


def _trello_get(path, authorization):
    # Only server-constructed paths on this fixed TLS endpoint receive credentials.
    conn = http.client.HTTPSConnection("api.trello.com", timeout=8)
    try:
        conn.request("GET", path, headers={"Authorization": authorization, "Accept": "application/json"})
        response = conn.getresponse()
        if response.status in (401, 403):
            raise HTTPException(422, "Trello denied access. Check the API key, token and board permissions.")
        if response.status == 404:
            raise HTTPException(404, "This Trello board or list is unavailable to this account.")
        if response.status == 429:
            raise HTTPException(429, "Trello is receiving too many requests. Try again shortly.")
        if response.status != 200:
            raise HTTPException(502, "Trello could not load the requested destinations.")
        limit = 2 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise HTTPException(502, "Trello returned too many destinations. Enter the list ID manually.")
        return json.loads(raw)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise HTTPException(502, "Could not read the destination list from Trello. Try again.") from None
    finally:
        conn.close()


def _trello_option(item):
    if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or
            not TRELLO_ID.fullmatch(item["id"]) or not isinstance(item.get("name"), str)):
        raise HTTPException(502, "Trello returned an invalid destination.")
    return {"id": item["id"], "name": item["name"]}


@router.post("/api/report-connections/trello-destinations")
def trello_destinations(user=Depends(auth.session_user), lookup: TrelloLookup = Depends(lookup_request)):
    if lookup.board_id and lookup.list_id:
        raise HTTPException(422, "Choose either a board or a list to look up.")
    with db.reading() as con:
        con.execute("BEGIN")
        if lookup.new_project:
            if user["role"] != "admin":
                raise HTTPException(403, "Workspace administrator access required.")
            cfg = dict.fromkeys(SECRET_FIELDS)
        else:
            pid = db.project_id()
            if auth.role_for(con, user["id"], pid) != "admin":
                raise HTTPException(403, "Project administrator access required.")
            cfg = _settings(con, pid)
    credentials = []
    for field in ("trello_key", "trello_token"):
        supplied = getattr(lookup, field)
        try:
            value = supplied.get_secret_value().strip() if supplied is not None else _secret(cfg, field)
        except DeliveryFailure:
            raise HTTPException(422, "Replace the Trello credentials to reconnect this account.") from None
        if not _valid_credential(value):
            raise HTTPException(422, "Enter a Trello API key and token with read access.")
        credentials.append(value)
    authorization = _trello_auth(*credentials)
    if lookup.list_id:
        item = _trello_get(f"/1/lists/{lookup.list_id}?fields=idBoard,name,closed", authorization)
        option = _trello_option(item)
        if item.get("closed"):
            raise HTTPException(404, "The saved Trello list is archived.")
        if not isinstance(item.get("idBoard"), str) or not TRELLO_ID.fullmatch(item["idBoard"]):
            raise HTTPException(502, "Trello returned an invalid board.")
        return {"board_id": item["idBoard"], "list_id": option["id"], "list_name": option["name"]}
    collection = "lists" if lookup.board_id else "boards"
    path = f"/1/boards/{lookup.board_id}/lists" if lookup.board_id else "/1/members/me/boards"
    items = _trello_get(path + "?filter=open&fields=name,closed", authorization)
    if not isinstance(items, list):
        raise HTTPException(502, "Trello returned an invalid destination list.")
    return {collection: [_trello_option(item) for item in items if not isinstance(item, dict) or not item.get("closed")]}


def deliver(cfg, report):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["mode"] == "trello":
        title = " ".join(report["description"].split())
        description = [report["description"]]
        if report["expected"]:
            description.append("Expected outcome\n" + report["expected"])
        if report["page_url"]:
            description.append("Page · " + report["page_url"])
        if report["app_version"]:
            description.append("Version · " + report["app_version"])
        description.append(f"QA Pilot · QA-{report['ticket_id']} · FB-{report['feedback_id']}")
        payload = {"idList":cfg["trello_list_id"], "name":f"QA-{report['ticket_id']} · {title[:140]}",
                   "desc":"\n\n".join(description)}
        headers["Authorization"] = _trello_auth(_secret(cfg, "trello_key"), _secret(cfg, "trello_token"))
        url = TRELLO_CARDS
    else:
        url = _webhook_url(cfg)
        payload = {"event":"report.created", **report}
        token = _secret(cfg, "webhook_token")
        if token:
            headers["Authorization"] = "Bearer " + token
        headers["Idempotency-Key"] = f"qa-pilot-{report['project_id']}-{report['feedback_id']}"
    status = _send(url, headers, payload)
    if not 200 <= status < 300:
        # The recipient explicitly rejects these requests. Treat other responses conservatively.
        safe = status in (400, 401, 403, 404, 405, 413, 415, 422, 429)
        raise DeliveryFailure(f"Endpoint returned HTTP {status}.", safe)


def process_one():
    with db.reading() as con:
        if not con.execute("SELECT 1 FROM report_deliveries WHERE status='queued' LIMIT 1").fetchone():
            return False
    with db.transaction() as con:
        row = con.execute("SELECT * FROM report_deliveries WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return False
        cfg = _settings(con, row["project_id"])
        report = con.execute("""SELECT f.id AS feedback_id,f.ticket_id,f.project_id,p.name AS project_name,
            f.description,f.expected,f.page_url,f.app_version,f.created_at FROM feedback f JOIN project p
            ON p.id=f.project_id WHERE f.id=? AND f.project_id=? AND p.archived=0""",
            (row["feedback_id"],row["project_id"])).fetchone()
        if not report or row["destination"] != _destination(cfg) or cfg["mode"] == "off":
            con.execute("""UPDATE report_deliveries SET status='cancelled',updated_at=?,
                error='Project or destination is no longer active.' WHERE id=?""", (db.now(),row["id"]))
            return True
        con.execute("UPDATE report_deliveries SET status='sending',updated_at=? WHERE id=?", (db.now(),row["id"]))
    status, error, retryable = "sent", "", False
    try:
        deliver(cfg, dict(report))
    except DeliveryFailure as exc:
        status, error, retryable = "failed", str(exc), exc.retryable
    except Exception:
        status, error = "failed", "Delivery could not be confirmed. Check the destination."
    with db.transaction() as con:
        con.execute("UPDATE report_deliveries SET status=?,error=?,retryable=?,updated_at=? WHERE id=? AND status='sending'",
                    (status,error,retryable,db.now(),row["id"]))
    return True


def _loop():
    while not _stop.is_set():
        try:
            if process_one():
                continue
        except Exception:
            logging.getLogger(__name__).error("Report delivery worker could not process its queue.")
        _stop.wait(1)


def start_worker():
    global _worker
    if _worker and _worker.is_alive():
        return
    with db.transaction() as con:
        con.execute("""UPDATE report_deliveries SET status='failed',retryable=0,updated_at=?,
            error='Delivery interrupted. Check the destination.' WHERE status='sending'""", (db.now(),))
    _stop.clear()
    _worker = threading.Thread(target=_loop, daemon=True, name="qa-report-delivery")
    _worker.start()


def stop_worker():
    _stop.set()
    if _worker:
        _worker.join(timeout=25)
