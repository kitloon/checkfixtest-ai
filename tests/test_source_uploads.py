import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import browser_jobs, codex_reviews, db, source_context
from backend.codex_source import SourceLookup
from test_generic_jobs import workspace


def upload(client, *entries):
    return client.post("/api/project-source/upload",
                       data={"paths": json.dumps([path for path, _ in entries])},
                       files=[("files", (Path(path).name, data)) for path, data in entries])


def test_upload_becomes_project_source_without_startup_or_automatic_sharing(workspace):
    admin = workspace["admin"]
    endpoint = "/api/project-source"
    local_repo = workspace["path"] / "local-project"
    local_repo.mkdir()
    original = local_repo / "original.ts"
    original.write_text("const keep = true;")
    admin.put(endpoint, json={"root": str(local_repo), "ai_excerpts": True}).raise_for_status()
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()

    uploaded = upload(admin, ("example/src/Page.ts", b"export const page = 'fixture';"),
                      ("example/docs/note.md", b"# Fixture"),
                      ("example/.env", b"SHOULD_NOT_BE_SAVED=yes"),
                      ("example/node_modules/example/index.js", b"dependency")).raise_for_status().json()
    root = Path(uploaded["root"])
    assert uploaded == {"root": str(root), "kind": "upload", "name": "example",
                        "file_count": 2, "ai_excerpts": False}
    assert original.read_text() == "const keep = true;"
    assert {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()} == {
        "example/src/Page.ts", "example/docs/note.md"}
    assert SourceLookup(str(root), "full_project", {}).names == ["example/docs/note.md", "example/src/Page.ts"]
    with db.reading() as con:
        assert not codex_reviews.startup_folder(con, 1)
        assert not browser_jobs.target_url(con)
    assert admin.get("/api/state").json()["source_settings"] == uploaded
    assert admin.put(endpoint, json={"root": str(root), "ai_excerpts": True}).json() == {
        **uploaded, "ai_excerpts": True}

    replacement = upload(admin, ("Utility.ts", b"export const value = 1;")).raise_for_status().json()
    assert replacement["name"] == "Utility.ts" and replacement["file_count"] == 1
    assert not root.exists()
    assert admin.put(endpoint, json={"root": ""}).json() == {"root": "", "ai_excerpts": False}
    assert not Path(replacement["root"]).exists()


def test_primary_source_file_list_is_project_scoped_and_skips_symlinks(workspace, monkeypatch):
    admin = workspace["admin"]
    endpoint = "/api/project-source/files"
    with TestClient(admin.app) as anonymous:
        assert anonymous.get(endpoint).status_code == 401
    assert workspace["customer"].get(endpoint).status_code == 403
    assert admin.get(endpoint).json() == {"files": []}

    checkout = workspace["path"] / "local-project"
    checkout.mkdir()
    outside = checkout / "Outside.ts"
    outside.write_text("const privateContent = true;")
    admin.put("/api/project-source", json={"root": str(checkout)}).raise_for_status()
    assert admin.get(endpoint).json() == {"files": []}

    uploaded = upload(admin, ("Saved/src/zeta.ts", b"export const zeta = 1;"),
                      ("Saved/src/alpha.ts", b"export const alpha = 1;")).raise_for_status().json()
    root = Path(uploaded["root"])
    (root / "Alias.ts").symlink_to(outside)
    (root / "OutsideDir").symlink_to(checkout, target_is_directory=True)
    assert admin.get(endpoint).json() == {"files": ["Saved/src/alpha.ts", "Saved/src/zeta.ts"]}

    other = admin.post("/api/projects", json={"name": "Separate project"}).raise_for_status().json()["id"]
    assert admin.get(endpoint, params={"project_id": other}).json() == {"files": []}
    assert admin.get(endpoint, params={"project_id": 999999}).status_code == 403

    monkeypatch.setattr(source_context, "MAX_UPLOAD_FILES", 1)
    assert admin.get(endpoint).json() == {"files": ["Saved/src/alpha.ts"]}
    root.rename(root.with_name("displaced-test-snapshot"))
    root.symlink_to(checkout, target_is_directory=True)
    assert admin.get(endpoint).json() == {"files": []}


@pytest.mark.parametrize(("entries", "status"), [
    ((("../escape.ts", b"outside"),), 422),
    ((("src/X.ts", b"a"), ("src/x.ts", b"b")), 422),
    (((".env", b"only private settings"),), 422),
    ((("TooBig.ts", b"x" * (1024 * 1024 + 1)),), 413),
])
def test_upload_rejection_preserves_current_source(workspace, entries, status):
    admin = workspace["admin"]
    previous = upload(admin, ("Existing.ts", b"const keep = true;")).raise_for_status().json()
    assert upload(admin, *entries).status_code == status
    assert admin.get("/api/state").json()["source_settings"] == previous
    assert upload(workspace["customer"], ("Blocked.ts", b"denied")).status_code == 403
    assert list(Path(previous["root"]).parent.iterdir()) == [Path(previous["root"])]


def test_single_picker_connects_folder_and_imports_files(workspace, monkeypatch):
    admin = workspace["admin"]
    folder = workspace["path"] / "local-project"
    folder.mkdir()
    first = folder / "First.ts"
    second = folder / "中文 文件.ts"
    first.write_text("export const first = 1;")
    second.write_text("export const second = 2;")
    secret = folder / ".env"
    secret.write_text("NOT_IMPORTED=yes")
    selected = iter([[], [folder], [folder], [folder, first], [first, second, secret]])
    monkeypatch.setattr(source_context, "choose_source_paths", lambda: next(selected))
    endpoint = "/api/project-source/pick-source"
    origin = "http://127.0.0.1:8377"

    with TestClient(admin.app, client=("127.0.0.1", 55555), base_url=origin,
                    headers={"Origin": origin}) as local:
        assert local.post(endpoint).status_code == 401
        local.cookies.set("qa_session", admin.cookies["qa_session"])
        assert local.post(endpoint, headers={"Origin": "https://invalid.example"}).status_code == 403
        assert local.post(endpoint).json() == {"source": None}
        assert local.get("/api/state").json()["source_settings"]["root"] == ""

        connected = {"root": str(folder.resolve()), "ai_excerpts": False}
        assert local.post(endpoint).json() == {"source": connected}
        assert not (workspace["path"] / "source-imports").exists()
        connected["ai_excerpts"] = True
        assert local.put("/api/project-source", json=connected).json() == connected
        assert local.post(endpoint).json() == {"source": connected}
        assert local.post(endpoint).status_code == 422
        assert local.get("/api/state").json()["source_settings"] == connected

        imported = local.post(endpoint).raise_for_status().json()["source"]
        root = Path(imported["root"])
        assert imported == {"root": str(root), "ai_excerpts": False,
                            "kind": "upload", "name": "Uploaded files", "file_count": 2}
        assert {path.name for path in root.iterdir()} == {first.name, second.name}
        assert (root / second.name).read_bytes() == second.read_bytes()
        assert folder.is_dir()


def test_native_upload_rejects_symlink_and_preserves_previous_source(workspace, monkeypatch):
    admin = workspace["admin"]
    previous = upload(admin, ("Existing.ts", b"export const keep = true;")).raise_for_status().json()
    original = workspace["path"] / "Original.ts"
    original.write_text("export const local = true;")
    alias = workspace["path"] / "Alias.ts"
    alias.symlink_to(original)
    monkeypatch.setattr(source_context, "choose_source_paths", lambda: [original, alias])
    origin = "http://127.0.0.1:8377"
    with TestClient(admin.app, client=("127.0.0.1", 55555), base_url=origin,
                    headers={"Origin": origin}) as local:
        local.cookies.set("qa_session", admin.cookies["qa_session"])
        assert local.post("/api/project-source/pick-source").status_code == 422
        assert local.get("/api/state").json()["source_settings"] == previous
        old_root = Path(previous["root"])
        assert list(old_root.parent.iterdir()) == [old_root]


def test_uploaded_link_is_project_scoped_and_requires_ticket_approval(workspace, monkeypatch):
    from backend import codex_cli, cross_project
    from test_generic_jobs import report

    admin = workspace["admin"]
    customer = workspace["customer"]
    other_project = admin.post("/api/projects", json={"name": "Other project"}).raise_for_status().json()["id"]
    other_params = {"project_id": other_project}
    local = workspace["path"] / "local-project"
    local.mkdir()
    primary = admin.put("/api/project-source", json={"root": str(local)}).raise_for_status().json()
    endpoint = "/api/project-source/links/upload"
    path = "Reference/Guide.md"
    marker = "Reference copy is private until approved"
    form = {"data": {"paths": json.dumps([path])}, "files": {"files": ("Guide.md", marker.encode())}}
    assert customer.post(endpoint, **form).status_code == 403
    response = admin.post(endpoint, **form).raise_for_status().json()
    entry, = response["linked_projects"]
    link_id = entry["project_id"]
    assert link_id < 0 and entry == {"project_id": link_id, "name": "Reference", "kind": "upload",
                                    "ready": True, "file_count": 1,
                                    "auto_approve_available": True, "auto_approve_enabled": False}
    assert admin.get("/api/state").json()["source_settings"] == primary
    assert admin.get("/api/project-source/links", params=other_params).json()["linked_projects"] == []
    unlink = {"project_id": link_id, "linked": False}
    admin.put("/api/project-source/links", params=other_params, json=unlink).raise_for_status()
    with db.reading() as con:
        root = Path(cross_project.targets(con, 1)[link_id]["root"])
    assert root.is_dir()

    claim = codex_reviews.claim
    monkeypatch.setattr(codex_reviews, "claim", lambda: None)
    admin.put("/api/codex-settings", json={"enabled": True}).raise_for_status()
    tid = report(customer)["ticket_id"]
    summary = {"summary": "Inspect the uploaded reference.", "correction_prompt": "Check the guide.",
               "needs_browser": False, "browser_reason": "", "test_data_action": False,
               "guided_browser": False, "source_confirmation": [], "question": ""}

    def respond(payload, image_path, instructions, schema, timeout):
        if "approved_linked_sources" not in payload:
            assert payload["linked_projects"] == [{"project_id": link_id, "name": "Reference"}]
            assert marker not in json.dumps(payload)
            return {**summary, "cross_project_requests": [{"project_id": link_id, "reason": "Read the guide."}]}
        if not payload["source_results"]:
            return {**summary, "requests": [{"project_id": link_id, "op": "read", "path": path,
                                             "query": "", "offset": 0, "start_line": 1, "end_line": 1}]}
        assert payload["source_results"][0]["result"]["lines"] == [{"line": 1, "text": marker}]
        return {**summary, "summary": marker, "requests": []}

    monkeypatch.setattr(codex_cli, "structured_call", respond)
    codex_reviews.perform(claim())
    saved = admin.get("/api/state").json()["codex_reviews"][str(tid)]
    assert saved["status"] == "waiting_for_approval"
    assert marker not in json.dumps(saved)
    admin.post(f"/api/tickets/{tid}/cross-project/decision", json={
        "request_id": saved["cross_project"]["id"], "decision": "approve"}).raise_for_status()
    codex_reviews.perform(claim())
    assert admin.get("/api/state").json()["codex_reviews"][str(tid)]["summary"] == marker

    auto_approve_url = "/api/project-source/links/auto-approve"
    response = admin.put(auto_approve_url, json={"project_id": link_id, "enabled": True}).raise_for_status().json()
    assert response["linked_projects"][0]["auto_approve_enabled"] is True
    automatic = report(customer)["ticket_id"]
    codex_reviews.perform(claim())
    auto_review = admin.get("/api/state").json()["codex_reviews"][str(automatic)]["cross_project"]
    assert auto_review["status"] == "approved" and auto_review["automatic"]

    assert admin.put("/api/project-source/links", json=unlink).raise_for_status().json()["linked_projects"] == []
    assert not root.exists()
    revoked = admin.get("/api/state").json()["codex_reviews"][str(tid)]
    assert revoked["status"] == "failed" and marker not in json.dumps(revoked)
