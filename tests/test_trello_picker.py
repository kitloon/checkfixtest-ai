import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from backend import report_delivery as delivery
from backend.main import app
from test_report_delivery import client, settings


LOOKUP = "/api/report-connections/trello-destinations"
BOARD = "1" * 24
LIST = "2" * 24


def test_project_and_new_destinations(client, monkeypatch):
    calls = []

    def lookup(path, auth):
        calls.append((path, auth))
        if path.startswith("/1/lists/"):
            return {"id": LIST, "name": "Incoming", "idBoard": BOARD}
        if path.startswith("/1/boards/"):
            return [{"id": LIST, "name": "Incoming"}]
        return [{"id": BOARD, "name": "Client A", "private": "hidden"},
                {"id": "3" * 24, "name": "Closed", "closed": True}]

    monkeypatch.setattr(delivery, "_trello_get", lookup)
    settings(client, 1, mode="trello", trello_list_id=LIST, trello_key="key-a", trello_token="token-a")
    board = client.post(LOOKUP, json={})
    assert board.json() == {"boards": [{"id": BOARD, "name": "Client A"}]}
    assert calls[-1][0] == "/1/members/me/boards?filter=open&fields=name,closed"
    assert client.post(LOOKUP, json={"board_id": BOARD}).json() == {"lists": [{"id": LIST, "name": "Incoming"}]}
    assert calls[-1] == (f"/1/boards/{BOARD}/lists?filter=open&fields=name,closed",
                         'OAuth oauth_consumer_key="key-a", oauth_token="token-a"')
    assert client.post(LOOKUP, json={"list_id": LIST}).json() == {
        "board_id": BOARD, "list_id": LIST, "list_name": "Incoming"}
    pid = client.post("/api/projects", json={"name": "Independent client"}).json()["id"]
    assert client.post(LOOKUP, params={"project_id": pid}, json={}).status_code == 422
    assert client.post(LOOKUP, json={"new_project": True}).status_code == 422
    assert client.post(LOOKUP, json={"board_id": "not-an-id", "trello_key": "never-echo"}).status_code == 422
    bad = client.post(LOOKUP, json={"trello_token": {"never-echo": 1}})
    assert bad.status_code == 422 and "never-echo" not in bad.text
    with closing(TestClient(app)) as member:
        assert member.post(LOOKUP, json={}).status_code == 401
        assert member.post("/api/auth/register", json={"email": "staff@example.test", "password": "member-password",
                                                       "name": "Member"}).is_success
        assert member.post(LOOKUP, json={}).status_code == 403
        assert member.post(LOOKUP, json={"new_project": True}).status_code == 403
    assert len(calls) == 3
    assert client.post(LOOKUP, json={"new_project": True, "trello_key": "other", "trello_token": "new-token"}).is_success
    assert '"other"' in calls[-1][1] and '"new-token"' in calls[-1][1]
    assert client.post(LOOKUP, json={}).is_success and '"token-a"' in calls[-1][1]


def test_destination_label_lifecycle(client):
    chosen = settings(client, 1, mode="trello", trello_list_id=LIST, trello_board_id=BOARD,
                      trello_board_name="Demo App", trello_list_name="Waiting List",
                      trello_token="token-a", trello_key="key-a")
    assert chosen["trello_list_name"] == "Waiting List"
    assert client.get("/api/projects/1/settings").json()["delivery"]["trello_board_id"] == BOARD
    off = settings(client, 1, version=chosen["version"], mode="off")
    assert off["trello_board_name"] == "Demo App"
    manual = settings(client, 1, version=off["version"], mode="trello", trello_list_id="4" * 24)
    assert all(manual[field] == "" for field in delivery.TRELLO_LABELS)


def test_saved_credentials_are_only_revealed_to_project_admins(client):
    route = "/api/report-connections/credentials/{}/reveal"
    config = settings(client, 1, mode="trello", trello_list_id=LIST,
                      trello_key="test-trello-key", trello_token="test-trello-token")
    settings(client, 1, version=config["version"], mode="webhook",
             webhook_url="https://example.test/reports", webhook_token="test-webhook-token")
    assert client.post(route.format("trello_key")).status_code == 400
    for name, value in (("trello_key", "test-trello-key"), ("trello_token", "test-trello-token"),
                        ("webhook_token", "test-webhook-token")):
        assert value not in client.get("/api/report-connections").text
        response = client.post(route.format(name), params={"project_id": 1})
        assert response.json() == {"value": value}
        assert response.headers["cache-control"] == "no-store"
    pid = client.post("/api/projects", json={"name": "Other delivery project"}).json()["id"]
    assert client.post(route.format("trello_key"), params={"project_id": pid}).status_code == 404
    assert client.post(route.format("webhook_url"), params={"project_id": 1}).status_code == 422
    with closing(TestClient(app)) as member:
        path = route.format("trello_token") + "?project_id=1"
        assert member.post(path).status_code == 401
        assert member.post("/api/auth/register", json={"email": "staff@example.test", "password": "member-password",
                                                       "name": "Member"}).is_success
        assert member.post(path).status_code == 403


def test_legacy_destination_remains_available():
    with closing(sqlite3.connect(":memory:")) as con:
        con.row_factory = sqlite3.Row
        con.execute("""CREATE TABLE report_delivery_settings(project_id INTEGER PRIMARY KEY,
            version INTEGER, mode TEXT, trello_list_id TEXT, webhook_url TEXT,
            trello_key BLOB, trello_token BLOB, webhook_token BLOB)""")
        con.execute("INSERT INTO report_delivery_settings VALUES(1,3,'trello',?,'',?,?,NULL)",
                    (LIST, b"encrypted", b"encrypted"))
        delivery.init_schema(con)
        delivery.init_schema(con)
        saved = delivery._settings(con, 1)
        assert saved["trello_list_id"] == LIST and saved["version"] == 3 and saved["trello_key"] == b"encrypted"
        assert all(saved[field] == "" for field in delivery.TRELLO_LABELS)


@pytest.mark.parametrize("status, expected", [(200, 200), (302, 502), (401, 422), (403, 422), (429, 429)])
def test_discovery_transport_is_read_only(client, monkeypatch, status, expected):
    calls = []

    class TrelloResponse:
        def __init__(self, host, timeout):
            assert host == "api.trello.com" and timeout > 0
            self.status = status

        def request(self, method, path, headers):
            assert method == "GET" and path.startswith("/1/members/me/boards?")
            assert "credential" not in path and "credential" in headers["Authorization"]
            calls.append(path)

        def getresponse(self):
            return self

        def read(self, size):
            assert size > 0
            return json.dumps([{"id": BOARD, "name": "Work"}]).encode()

        def close(self):
            pass

    monkeypatch.setattr(delivery.http.client, "HTTPSConnection", TrelloResponse)
    response = client.post(LOOKUP, json={"new_project": True, "trello_key": "test", "trello_token": "credential"})
    assert response.status_code == expected and len(calls) == 1 and "credential" not in response.text
