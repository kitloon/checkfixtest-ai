import json
import shutil
import socket
import subprocess
import sys

import pytest

from backend import auto_repair_runner, claude_cli, codex_cli


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q")
    (root / "page.py").write_text('title = "Old"\n', encoding="utf-8")
    (root / "check.py").write_text('from page import title\nassert title == "New"\n', encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (root / "qa-pilot.json").write_text(json.dumps({"tests": [sys.executable, "check.py"]}), encoding="utf-8")
    git(root, "add", ".")
    git(root, "-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-qm", "Fixture")
    return root


def make_proposal(monkeypatch, replacement='title = "New"', edit_path="page.py", *, extra_queries=()):
    requests = [{
        "op": "read", "path": "page.py", "query": "", "start_line": 1, "end_line": 1, "offset": 0,
    }]
    requests.extend({
        "op": "search", "path": "", "query": query, "start_line": 0, "end_line": 0, "offset": 0,
    } for query in extra_queries)
    edits = [{"path": edit_path, "before": 'title = "Old"', "after": replacement}]

    def propose(payload, instructions, model, *, timeout):
        assert payload["handoff"] == "Change the title from Old to New."
        if payload["source_results"]:
            assert len(payload["source_results"]) == min(len(requests), 3)
            result = payload["source_results"][0]["result"]
            assert result["path"] == "page.py"
            assert result["lines"] == [{"line": 1, "text": 'title = "Old"'}]
            return model.model_validate({"summary": "Updated the page title.", "requests": [], "edits": edits})
        return model.model_validate({"summary": "", "requests": requests, "edits": []})

    monkeypatch.setattr(claude_cli, "call_typed", propose)


def test_repairs_and_tests_retained_worktree_without_touching_checkout(repository, tmp_path, monkeypatch):
    protected = '\ntoken = settings.token\n'
    (repository / "page.py").write_text('title = "Old"\n' + protected)
    git(repository, "add", "page.py")
    git(repository, "-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-qm", "Token field fixture")
    (repository / "check.py").write_text('from pathlib import Path\nassert Path("page.py").read_text().startswith(\'title = "New"\')\n')
    git(repository, "add", "check.py")
    git(repository, "-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-qm", "Read the changed source")

    def direct(path, prompt, current, env):
        assert "Keep changes unstaged and uncommitted" in prompt
        assert current()
        page = path / "page.py"
        page.write_text(page.read_text().replace('title = "Old"', 'title = "New"'))

    monkeypatch.setattr(codex_cli, "repair_worktree", direct)
    revision = git(repository, "rev-parse", "HEAD")
    (repository / "page.py").write_text('title = "Uncommitted work"\n', encoding="utf-8")
    path = tmp_path / "repairs" / "1"
    progress = []
    result = auto_repair_runner.repair(repository, path, "Change the title from Old to New.", "codex", lambda: True,
                                      progress=progress.append)

    assert progress == [
        "Preparing an isolated Git worktree and its test command.",
        "Codex is working directly in the repair worktree with Full Access.",
        "Running developer tests on the repaired code.",
    ]
    assert result.summary == "Changed files: page.py"
    assert result.tests.startswith("Passed: ") and result.tests.endswith("check.py")
    assert result.worktree_path == str(path)
    assert result.build_version == auto_repair_runner.build_version(path)
    assert git(path, "rev-parse", "HEAD") == revision
    assert (path / "page.py").read_text() == 'title = "New"\n' + protected
    assert (repository / "page.py").read_text() == 'title = "Uncommitted work"\n'
    assert git(repository, "rev-parse", "HEAD") == revision

    (path / "page.py").write_text('title = "Changed again"\n', encoding="utf-8")
    assert result.build_version != auto_repair_runner.build_version(path)


@pytest.mark.parametrize("edit_path", ["../project/page.py", "check.py", "qa-pilot.json"])
def test_unread_or_non_source_target_cannot_be_edited(repository, tmp_path, monkeypatch, edit_path):
    make_proposal(monkeypatch, edit_path=edit_path)
    path = tmp_path / "repairs" / "1"
    with pytest.raises(auto_repair_runner.RepairFailure, match="outside the verified project files"):
        auto_repair_runner.repair(repository, path, "Change the title from Old to New.", "claude", lambda: True)
    assert (path / "page.py").read_text() == 'title = "Old"\n'


def test_failed_developer_test_retains_edits_without_a_result(repository, tmp_path, monkeypatch):
    make_proposal(monkeypatch, replacement='title = "Incorrect"')
    path = tmp_path / "repairs" / "1"
    with pytest.raises(auto_repair_runner.RepairFailure, match="Developer tests failed"):
        auto_repair_runner.repair(repository, path, "Change the title from Old to New.", "claude", lambda: True)
    assert (path / "page.py").read_text() == 'title = "Incorrect"\n'
    assert (repository / "page.py").read_text() == 'title = "Old"\n'


def test_environment_block_is_recorded_separately_from_the_candidate(repository, tmp_path, monkeypatch):
    make_proposal(monkeypatch)

    def run_tests(*args):
        raise auto_repair_runner.RepairFailure("Missing local test runtime.", environment_blocked=True)

    monkeypatch.setattr(auto_repair_runner, "_run_tests", run_tests)
    result = auto_repair_runner.repair(repository, tmp_path / "candidate", "Change the title from Old to New.",
                                      "claude", lambda: True, allow_independent_verification=True)
    assert result.developer_tests_blocked and "Missing local test runtime." in result.tests
    assert result.build_version == auto_repair_runner.build_version(result.worktree_path)


def test_repair_agent_diagnoses_developer_failure_then_retries(repository, tmp_path, monkeypatch):
    requests = []

    def repair_with_codex(path, prompt, current, env):
        requests.append(prompt)
        title = "New" if len(requests) > 1 else "Wrong"
        (path / "page.py").write_text(f'title = "{title}"\n')

    monkeypatch.setattr(codex_cli, "repair_worktree", repair_with_codex)
    result = auto_repair_runner.repair(repository, tmp_path / "candidate", "Change the title from Old to New.",
                                      "codex", lambda: True, allow_independent_verification=True)
    assert len(requests) == 2 and "AssertionError" in requests[1]
    assert not result.developer_tests_blocked and result.tests.startswith("Passed:")


def test_validation_retry_preserves_the_prepared_build(repository, tmp_path, monkeypatch):
    previous = auto_repair_runner._checkout(repository, tmp_path / "previous")
    (previous / "page.py").write_text('title = "New"\n')
    build = auto_repair_runner.build_version(previous)

    def must_not_repair(*args):
        pytest.fail("Rechecking an unchanged repair should not repeat the code changes.")

    monkeypatch.setattr(codex_cli, "repair_worktree", must_not_repair)
    result = auto_repair_runner.repair(repository, tmp_path / "retry", "Change the title from Old to New.",
                                      "codex", lambda: True, previous_worktree=previous)
    assert result.build_version == auto_repair_runner.build_version(previous) == build
    assert (repository / "page.py").read_text() == 'title = "Old"\n'


@pytest.mark.parametrize("new_failure", [False, True])
def test_node_repair_reuses_matching_dependencies_and_compares_failures(repository, tmp_path, monkeypatch, new_failure):
    runtime = auto_repair_runner._project_environment()["PATH"]
    if not (shutil.which("node", path=runtime) and shutil.which("npm", path=runtime)):
        pytest.skip("Node and npm are needed to exercise the approved test command")
    (repository / "qa-pilot.json").unlink()
    (repository / ".gitignore").write_text("node_modules/\n")
    (repository / "package.json").write_text(json.dumps({"scripts": {"test": "node --test qa.test.cjs"}}))
    (repository / "package-lock.json").write_text('{"lockfileVersion": 3}')
    (repository / "qa.test.cjs").write_text("""
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
test('existing failure', () => assert.fail('existing assertion'));
test('dependencies and changed code', () => {
  assert.equal(require('qa-fixture'), 'ready');
  assert.notEqual(fs.readFileSync('page.py', 'utf8'), 'Broken');
});
""")
    dependency = repository / "node_modules" / "qa-fixture"
    dependency.mkdir(parents=True)
    (dependency / "index.js").write_text("module.exports = 'ready';\n")
    git(repository, "add", "-A")
    git(repository, "-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-qm", "Node test fixture")

    def repair_with_codex(path, prompt, current, env):
        assert (path / "node_modules" / "qa-fixture" / "index.js").is_file()
        (path / "page.py").write_text("Broken" if new_failure else 'title = "New"\n')

    monkeypatch.setattr(codex_cli, "repair_worktree", repair_with_codex)
    path = tmp_path / "candidate"
    options = {"allow_independent_verification": True}
    if new_failure:
        with pytest.raises(auto_repair_runner.RepairFailure, match="Failed test: dependencies and changed code"):
            auto_repair_runner.repair(repository, path, "Repair title", "codex", lambda: True, **options)
    else:
        result = auto_repair_runner.repair(repository, path, "Repair title", "codex", lambda: True, **options)
        assert result.developer_tests_baseline_failures
        assert "No new failing tests" in result.tests
    assert "qa-pilot-baseline-" not in git(repository, "worktree", "list")


def test_developer_tests_have_worktree_scoped_writes_and_no_network(repository, tmp_path, monkeypatch):
    make_proposal(monkeypatch)
    original = repository / "page.py"
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        (repository / "check.py").write_text(f"""
from pathlib import Path
import socket
from page import title
assert title == "New"
original = Path({str(original)!r})
for operation in (original.read_text, lambda: original.write_text("unexpected overwrite")):
    try:
        operation()
    except PermissionError:
        pass
    else:
        raise AssertionError("Original checkout must be inaccessible.")
try:
    with socket.create_connection(("127.0.0.1", {port}), timeout=2):
        raise AssertionError("Network access must be denied.")
except PermissionError:
    pass
""", encoding="utf-8")
        git(repository, "add", "check.py")
        git(repository, "-c", "user.name=QA", "-c", "user.email=qa@example.test", "commit", "-qm", "Isolation checks")
        path = tmp_path / "repairs" / "1"
        result = auto_repair_runner.repair(repository, path, "Change the title from Old to New.", "claude", lambda: True)
    assert result.tests.startswith("Passed: ")
    assert original.read_text() == 'title = "Old"\n'
