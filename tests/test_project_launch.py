import json
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from backend import project_launch


BACKEND = "http://127.0.0.1:4021/health"
WEBSITE = "http://127.0.0.1:4022/"
REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def no_real_launches(monkeypatch):
    monkeypatch.setattr(project_launch, "_workspaces", {})
    monkeypatch.setattr(project_launch, "_project_roots", {})
    monkeypatch.setattr(project_launch.project_browser, "folder_servers", lambda _root: ())
    monkeypatch.setattr(project_launch, "_listening", lambda _url: False)
    monkeypatch.setattr(project_launch, "_ready", lambda _url: False)
    monkeypatch.setattr(project_launch, "_listener_in_folder", lambda _url, _folder: False)
    monkeypatch.setattr(project_launch.subprocess, "Popen", lambda *a, **kw: pytest.fail("Unexpected process start"))
    monkeypatch.setattr(project_launch.os, "killpg", lambda *a, **kw: pytest.fail("Unexpected process stop"))


def write_manifest(root):
    (root / "backend").mkdir()
    (root / "web").mkdir()
    manifest = {"website": WEBSITE, "services": [
        {"name": "Backend", "cwd": "backend", "argv": ["python3", "-m", "example"], "ready": BACKEND},
        {"name": "Web", "cwd": "web", "argv": ["npm", "run", "dev"], "ready": WEBSITE},
    ]}
    (root / "qa-pilot.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def test_manifest_starts_services_in_order_and_reuses_owned_children(tmp_path, monkeypatch):
    write_manifest(tmp_path)
    available = set()
    processes = []
    stops = []

    def start(args, **kwargs):
        process = SimpleNamespace(pid=1000 + len(processes), poll=lambda: None)
        processes.append((args, kwargs, process))
        return process

    monkeypatch.setattr(project_launch.subprocess, "Popen", start)
    monkeypatch.setattr(project_launch.os, "killpg", lambda pid, _sig: stops.append(pid))
    monkeypatch.setattr(project_launch, "_listening", lambda url: url in available)
    monkeypatch.setattr(project_launch, "_ready", lambda url: url in available)
    monkeypatch.setattr(project_launch, "_listener_in_folder", lambda url, folder: (
        url in available and folder.name == ("backend" if url == BACKEND else "web")))
    monkeypatch.setenv("QA_AI_API_KEY", "should-never-reach-project")
    monkeypatch.setenv("PATH", "/usr/bin:.:relative:/bin")

    assert project_launch.ensure_started(tmp_path, 12).phase == "starting"
    assert project_launch.ensure_started(tmp_path, 13).phase == "starting"
    assert [item[1]["cwd"].name for item in processes] == ["backend"]
    assert processes[0][1]["env"]["PATH"] == "/usr/bin:/bin"
    assert "QA_AI_API_KEY" not in processes[0][1]["env"]
    assert processes[0][1]["start_new_session"] is True
    assert project_launch.ready_site(tmp_path, 12) == ""

    available.add(BACKEND)
    assert project_launch.ensure_started(tmp_path, 12).phase == "starting"
    assert [item[1]["cwd"].name for item in processes] == ["backend", "web"]
    available.add(WEBSITE)
    assert project_launch.ensure_started(tmp_path, 12) == project_launch.LaunchStatus("ready", WEBSITE)
    assert project_launch.ready_site(tmp_path, 13) == WEBSITE
    assert project_launch.ready_site(tmp_path, 14) == ""
    assert project_launch.ready_site(tmp_path / "web", 12) == ""

    available.remove(BACKEND)
    assert project_launch.ready_site(tmp_path, 12) == ""
    project_launch.stop_project(12)
    assert stops == []
    project_launch.stop_all()
    assert stops == [1001, 1000]


def test_adopt_existing_linked_listeners_without_owning_them(tmp_path, monkeypatch):
    write_manifest(tmp_path)
    monkeypatch.setattr(project_launch, "_listening", lambda _url: True)
    monkeypatch.setattr(project_launch, "_ready", lambda _url: True)
    monkeypatch.setattr(project_launch, "_listener_in_folder", lambda _url, _folder: True)
    assert project_launch.ensure_started(tmp_path, 1) == project_launch.LaunchStatus("ready", WEBSITE)
    project_launch.stop_project(1)
    assert project_launch.ready_site(tmp_path, 1) == ""


def test_refuse_a_ready_port_owned_by_another_project(tmp_path, monkeypatch):
    write_manifest(tmp_path)
    monkeypatch.setattr(project_launch, "_listening", lambda _url: True)
    status = project_launch.ensure_started(tmp_path, 1)
    assert status.phase == "blocked"
    assert "another local process" in status.note
    assert project_launch.ready_site(tmp_path, 1) == ""


def test_isolated_repair_does_not_adopt_an_existing_site(tmp_path, monkeypatch):
    write_manifest(tmp_path)
    monkeypatch.setattr(project_launch, "_listening", lambda _url: True)
    monkeypatch.setattr(project_launch, "_listener_in_folder", lambda *args, **kwargs: True)
    assert project_launch.ensure_started(tmp_path, -42, isolated=True).phase == "blocked"
    assert project_launch.isolated_ready_site(tmp_path, -42) == ""
    project_launch.stop_project(-42)


def test_isolated_repair_ready_site_requires_owned_group_on_every_service(tmp_path, monkeypatch):
    manifest = write_manifest(tmp_path)
    manifest["tests"] = ["python3", "-m", "unittest"]
    (tmp_path / "qa-pilot.json").write_text(json.dumps(manifest), encoding="utf-8")
    owners = {}
    started = []

    def start(service, *, launch, root):
        started.append(service.argv)
        owners[service.ready] = 3000 + len(started)
        return SimpleNamespace(pid=owners[service.ready], poll=lambda: None)

    monkeypatch.setattr(project_launch, "_spawn", start)
    monkeypatch.setattr(project_launch, "_listening", lambda url: url in owners)
    monkeypatch.setattr(project_launch, "_ready", lambda url: url in owners)
    monkeypatch.setattr(project_launch, "_listener_in_folder", lambda url, cwd, *, group: owners.get(url) == group)
    monkeypatch.setattr(project_launch.os, "killpg", lambda *_: None)

    assert project_launch.ensure_started(tmp_path, -42, isolated=True).phase == "starting"
    assert project_launch.ensure_started(tmp_path, -42, isolated=True).phase == "starting"
    assert project_launch.ensure_started(tmp_path, -42, isolated=True) == project_launch.LaunchStatus("ready", WEBSITE)
    assert started == [("python3", "-m", "example"), ("npm", "run", "dev")]
    assert project_launch.isolated_ready_site(tmp_path, -42) == WEBSITE
    assert project_launch.isolated_ready_site(tmp_path / "web", -42) == ""
    owners[BACKEND] = 9000
    assert project_launch.isolated_ready_site(tmp_path, -42) == ""
    project_launch.stop_project(-42)


@pytest.mark.skipif(not project_launch._SANDBOX.is_file(), reason="Requires macOS sandbox-exec")
def test_isolated_service_cannot_read_or_write_a_sibling_or_use_an_undeclared_port(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    root = tmp_path / "repair"
    root.mkdir()
    sibling = tmp_path / "sibling.txt"
    sibling.write_text("original")
    probe = root / "probe.py"
    probe.write_text("""import socket
import sys
from pathlib import Path

def blocked(operation):
    try:
        operation()
    except PermissionError:
        return
    raise AssertionError("Host access was not contained")

outside = Path(sys.argv[1])
blocked(outside.read_text)
blocked(lambda: outside.write_text("changed"))
blocked(lambda: socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=1))
Path("contained.txt").write_text("isolated")
""")
    with socket.socket() as unrelated:
        unrelated.bind(("127.0.0.1", 0))
        unrelated.listen()
        service = project_launch._Service("Site", root, (sys.executable, str(probe), str(sibling),
                                                         str(unrelated.getsockname()[1])))
        launch = project_launch._Launch("", (service,), isolated=True)
        try:
            process = project_launch._spawn(service, launch=launch, root=root)
            assert process.wait(timeout=10) == 0
        finally:
            if launch.scratch:
                launch.scratch.cleanup()
    assert (root / "contained.txt").read_text() == "isolated"
    assert sibling.read_text() == "original"


def test_startup_failure_is_persisted_without_restarting_same_command(tmp_path, monkeypatch):
    write_manifest(tmp_path)
    calls = []
    process = SimpleNamespace(pid=1234, poll=lambda: 1)

    def start(service):
        calls.append(service)
        return process

    monkeypatch.setattr(project_launch, "_spawn", start)
    assert project_launch.ensure_started(tmp_path, 1).phase == "starting"
    failed = project_launch.ensure_started(tmp_path, 1)
    assert failed.phase == "blocked" and "Backend stopped" in failed.note
    assert project_launch.ensure_started(tmp_path, 1) == failed
    project_launch.stop_project(1)
    assert len(calls) == 1


def test_conventional_uni_app_uses_installed_h5_binary_without_shell(tmp_path, monkeypatch):
    package = {"scripts": {"start": "uni --mode production", "dev:h5": "uni"}}
    (tmp_path / "package.json").write_text(json.dumps(package), encoding="utf-8")
    binary = tmp_path / "node_modules" / ".bin" / "uni"
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o755)
    calls = []

    def start(service):
        calls.append(service)
        return SimpleNamespace(pid=1234, poll=lambda: None)

    monkeypatch.setattr(project_launch, "_spawn", start)
    assert project_launch.ensure_started(tmp_path, 1).phase == "starting"
    assert calls[0].argv == (str(binary), "--host", "127.0.0.1")
    monkeypatch.setattr(project_launch.project_browser, "folder_servers", lambda _root: (WEBSITE,))
    assert project_launch.ensure_started(tmp_path, 1) == project_launch.LaunchStatus("ready", WEBSITE)
    assert project_launch.ready_site(tmp_path, 1) == ""


def test_reuse_running_linked_site_without_inventing_a_command(tmp_path, monkeypatch):
    monkeypatch.setattr(project_launch.project_browser, "folder_servers", lambda _root: (WEBSITE,))
    assert project_launch.ensure_started(tmp_path, 1) == project_launch.LaunchStatus("ready", WEBSITE)


def test_project_node_runtime_uses_explicit_standalone_bin_only_for_child(tmp_path, monkeypatch):
    import os

    node_dir = tmp_path / "node-bin"
    node_dir.mkdir()
    (node_dir / "node").touch(mode=0o755)
    monkeypatch.setenv("QA_PROJECT_NODE_DIR", str(node_dir))
    monkeypatch.setenv("PATH", "/usr/bin")
    calls = []
    monkeypatch.setattr(project_launch.subprocess, "Popen", lambda *_, **opts: calls.append(opts["env"]))
    project_launch._spawn(project_launch._Service("Website", tmp_path, ("node", "dev.js")))
    assert calls[0]["PATH"] == str(node_dir) + ":/usr/bin"
    assert "QA_PROJECT_NODE_DIR" not in calls[0]
    assert os.environ["PATH"] == "/usr/bin"


@pytest.mark.parametrize("fields", [
    {"cwd": "../outside"}, {"cwd": "/tmp"}, {"cwd": "escape"},
    {"ready": "https://outside.example/app:4021"}, {"ready": "http://token@localhost:4021/"},
    {"ready": "http://localhost:4021/?secret=value"}, {"argv": ["sh", "-c", "not run"]},
    {"argv": ["./escape"]},
])
def test_manifest_cannot_escape_or_probe_unrelated_host(tmp_path, fields):
    root = tmp_path / "project"
    root.mkdir()
    manifest = write_manifest(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    (root / "backend" / "escape").symlink_to(outside, target_is_directory=True)
    manifest["services"][0].update(fields)
    (root / "qa-pilot.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert project_launch.ensure_started(root, 1).phase == "blocked"


def test_conventional_fallback_does_not_invoke_shell_or_production(tmp_path):
    package = {"scripts": {"dev": "npm install && vite", "start": "next start"}}
    (tmp_path / "package.json").write_text(json.dumps(package), encoding="utf-8")
    assert project_launch.ensure_started(tmp_path, 1).phase == "blocked"


def test_plan_discovers_one_nested_frontend_and_leaves_ambiguous_packages_unstarted(tmp_path):
    def make_frontend(folder):
        binary = folder / 'node_modules' / '.bin' / 'vite'
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o755)
        (folder / 'package.json').write_text(json.dumps({'scripts': {'dev': 'vite'}}), encoding='utf-8')
        return binary

    root = tmp_path.resolve()
    binary = make_frontend(root / 'apps' / 'admin')
    _, services = project_launch._plan(root)
    assert len(services) == 1
    assert services[0].cwd == root / 'apps' / 'admin'
    assert services[0].argv == (str(binary), '--host', '127.0.0.1')

    make_frontend(root / 'web')
    with pytest.raises(project_launch.LaunchError, match='Several frontend packages'):
        project_launch._plan(root)
