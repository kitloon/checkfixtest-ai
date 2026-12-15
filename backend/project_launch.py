"""Start owner-approved local project services without executing report text."""

import http.client
import json
import os
import re
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from . import project_browser

_MANIFEST = "qa-pilot.json"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_ENV_KEYS = {"HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT"}
_WEB_COMMANDS = {"vite": {"dev", "serve"}, "uni": {"dev"}, "next": {"dev"}, "astro": {"dev"},
                 "nuxt": {"dev"}, "vue-cli-service": {"serve"}, "react-scripts": {"start"},
                 "ng": {"serve"}, "webpack": {"serve"}, "webpack-dev-server": {"serve"}}
_IMPLICIT_SERVE = {"vite", "uni", "webpack-dev-server"}
_SANDBOX = Path("/usr/bin/sandbox-exec")
_RUNTIME_DIRS = ("/System", "/Library/Developer", "/Applications/Xcode.app", "/usr/bin", "/usr/lib", "/usr/libexec",
                 "/bin", "/sbin", "/opt/homebrew", "/usr/local/bin", "/usr/local/lib", "/usr/local/Cellar",
                 "/usr/local/Frameworks", "/usr/local/opt", "/usr/share/locale", "/private/var/db/timezone")
_lock = threading.RLock()
_workspaces = {}
_project_roots = {}


@dataclass(frozen=True)
class LaunchStatus:
    phase: str
    site_url: str = ""
    note: str = ""


@dataclass(frozen=True)
class _Service:
    name: str
    cwd: Path
    argv: tuple[str, ...]
    ready: str = ""


@dataclass
class _Launch:
    website: str
    services: tuple[_Service, ...]
    isolated: bool = False
    projects: set[int] = field(default_factory=set)
    processes: dict[str, subprocess.Popen] = field(default_factory=dict)
    status: LaunchStatus = field(default_factory=lambda: LaunchStatus("starting"))
    scratch: Optional[tempfile.TemporaryDirectory] = None


class LaunchError(ValueError):
    pass


def _read_json(root, name):
    path = root / name
    try:
        if not path.is_file() or path.resolve(strict=True) != path or path.stat().st_size > 256_000:
            raise ValueError()
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError, UnicodeError, RuntimeError):
        raise LaunchError(f"Check that {name} is a readable JSON file in the project folder.") from None


def _local_http_url(value):
    if not isinstance(value, str) or not value or len(value) > 1000 or any(char.isspace() for char in value):
        raise LaunchError("Give each service a loopback HTTP readiness URL.")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or parsed.hostname not in _LOCAL_HOSTS or not parsed.port
                or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError()
    except ValueError:
        raise LaunchError("Use a loopback HTTP URL with a port and without credentials or query parameters.") from None
    return value


def _manifest_services(root):
    data = _read_json(root, _MANIFEST)
    if (not isinstance(data, dict) or set(data) - {"website", "services", "tests"}
            or "website" not in data or not isinstance(data.get("services"), list)):
        raise LaunchError(f"List the website and services in {_MANIFEST}.")
    if "tests" in data and (not isinstance(data["tests"], list) or not 1 <= len(data["tests"]) <= 30
                            or not all(isinstance(arg, str) and arg.strip() and len(arg) <= 500
                                       and all(ord(char) >= 32 for char in arg) for arg in data["tests"])):
        raise LaunchError(f"Give tests an array of command arguments in {_MANIFEST}.")
    website = _local_http_url(data["website"])
    if not 1 <= len(data["services"]) <= 8:
        raise LaunchError(f"List one to eight local services in {_MANIFEST}.")
    services = []
    names = set()
    ready_ports = set()
    for item in data["services"]:
        if not isinstance(item, dict) or set(item) != {"name", "cwd", "argv", "ready"}:
            raise LaunchError("Each service needs a name, cwd, argv and ready URL.")
        name, relative, argv = item["name"], item["cwd"], item["argv"]
        if not isinstance(name, str) or not re.fullmatch(r"[\w -]{1,60}", name) or name in names:
            raise LaunchError("Give each service a unique short name.")
        names.add(name)
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise LaunchError("Use a service working directory inside the project folder.")
        try:
            cwd = (root / relative).resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            raise LaunchError(f"The working directory for {name} does not exist.") from None
        if not cwd.is_relative_to(root) or not cwd.is_dir():
            raise LaunchError("Use a service working directory inside the project folder.")
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 32
                or any(not isinstance(arg, str) or not arg or len(arg) > 1000 or any(ord(c) < 32 for c in arg) for arg in argv)):
            raise LaunchError("Give each service an array of command arguments.")
        executable = Path(argv[0])
        if not executable.is_absolute() and ("/" in argv[0] or "\\" in argv[0]):
            try:
                if not (cwd / executable).resolve(strict=True).is_relative_to(root):
                    raise ValueError()
            except (OSError, ValueError, RuntimeError):
                raise LaunchError("Use a project executable or an installed runtime.") from None
        if executable.name in {"bash", "sh", "zsh", "fish", "dash", "ksh", "cmd", "powershell", "pwsh"} and any(
                arg in {"-c", "-lc", "-ic", "-Command", "/c"} or re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg) for arg in argv[1:]):
            raise LaunchError("Reference a project startup script instead of a shell command string.")
        ready = _local_http_url(item["ready"])
        port = urlsplit(ready).port
        if port in ready_ports:
            raise LaunchError("Give each service a distinct readiness port.")
        ready_ports.add(port)
        services.append(_Service(name, cwd, tuple(argv), ready))
    if not any(urlsplit(item.ready)[:2] == urlsplit(website)[:2] for item in services):
        raise LaunchError("The website must use the origin of a declared local service.")
    return website, tuple(services)


def _conventional_services(root):
    if not (root / "package.json").exists():
        raise LaunchError(f"No standard web startup was found. Declare the project services in {_MANIFEST}.")
    package = _read_json(root, "package.json")
    scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
    if not isinstance(scripts, dict):
        raise LaunchError("Check the project scripts in package.json.")
    for name in ("dev", "dev:h5", "start"):
        script = scripts.get(name)
        if not isinstance(script, str) or not script.strip() or re.search(r"[&|<>;`$\\\n\r]", script):
            continue
        try:
            tokens = shlex.split(script)
        except ValueError:
            continue
        command = tokens[0]
        args = tokens[1:]
        if command not in _WEB_COMMANDS:
            continue
        explicit_mode = args[0] if args and not args[0].startswith("-") else ""
        if explicit_mode and explicit_mode not in _WEB_COMMANDS[command]:
            continue
        if not explicit_mode and command not in _IMPLICIT_SERVE:
            continue
        if any(re.search(r"(?:^|[=:-])(?:prod(?:uction)?|deploy|staging|publish)(?:$|[=:-])", arg, re.I)
               for arg in args):
            continue
        if command == "uni" and any(arg == "-p" or arg.startswith(("-p=", "--platform")) for arg in args):
            continue
        host_flag = "--hostname" if command == "next" else "--host"
        if any(re.match(r"^(?:--host(?:name)?|-[Hh])(?:$|=)", arg) for arg in args):
            # Prefer the conventional project start only when it leaves host binding to the launcher.
            continue
        executable = root / "node_modules" / ".bin" / command
        try:
            ready = executable.resolve(strict=True).is_relative_to(root) and executable.is_file() and os.access(executable, os.X_OK)
        except (OSError, ValueError, RuntimeError):
            ready = False
        if not ready:
            raise LaunchError("The local web runtime is missing. Install the project's development dependencies first.")
        if command != "react-scripts":
            args += [host_flag, "127.0.0.1"]
        return "", (_Service("Website", root, (str(executable), *args)),)
    raise LaunchError(f"No standard development web script was found. Declare the local startup in {_MANIFEST}.")


def _plan(root):
    if (root / _MANIFEST).exists() or (root / _MANIFEST).is_symlink():
        return _manifest_services(root)
    try:
        return _conventional_services(root)
    except LaunchError:
        candidates = []
        for name in ("admin", "app", "client", "frontend", "web"):
            for parent in (root, root / "apps"):
                folder = parent / name
                if not (folder / "package.json").is_file() or folder.resolve() != folder:
                    continue
                try:
                    candidates.append(_conventional_services(folder))
                except LaunchError:
                    continue
        if len(candidates) > 1:
            raise LaunchError("Several frontend packages could serve this project. Provide the page to test.") from None
        if candidates:
            return candidates[0]
        raise


def _ready(url):
    target = urlsplit(url)
    if target.scheme == "https":
        # This probe sends no credentials. The browser still validates the site's TLS.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=0.5, context=context)
    else:
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=0.5)
    try:
        connection.request("HEAD", target.path or "/")
        status = connection.getresponse().status
        return 200 <= status < 400 or status in {401, 403, 405}
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _listening(url):
    target = urlsplit(url)
    try:
        with socket.create_connection((target.hostname, target.port), timeout=0.5):
            return True
    except OSError:
        return False


def _listener_in_folder(url, folder, *, group=None):
    target = urlsplit(url)
    records = project_browser._inspect(["lsof", "-nP", f"-iTCP:{target.port}", "-sTCP:LISTEN", "-Fpn"])
    hosts = {target.hostname, "*", "0.0.0.0", "[::]"}
    if target.hostname in {"localhost", "::1"}:
        hosts.add("[::1]")
    if target.hostname == "localhost":
        hosts.add("127.0.0.1")
    candidates = set()
    pid = None
    for line in records.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = line[1:]
        elif pid and line.startswith("n") and line[1:].rsplit(":", 1)[0] in hosts:
            candidates.add(pid)
            if group is not None and line[1:].rsplit(":", 1)[0] in {"*", "0.0.0.0", "[::]"}:
                return False
    if not candidates:
        return False
    if group is not None:
        try:
            if any(os.getpgid(int(candidate)) != group for candidate in candidates):
                return False
        except OSError:
            return False
    directories = project_browser._inspect(["lsof", "-nP", "-a", "-p", ",".join(sorted(candidates)), "-d", "cwd", "-Fn"])
    directory_names = [Path(line[1:]) for line in directories.splitlines() if line.startswith("n/")]
    return len(directory_names) == len(candidates) and all(path.is_relative_to(folder) for path in directory_names)


def _isolated_service(service, launch, root, env, node_dir):
    if not _SANDBOX.is_file():
        raise LaunchError("This host does not have the isolated browser-test runtime.")
    if launch.scratch is None:
        launch.scratch = tempfile.TemporaryDirectory(prefix="qa-pilot-browser-test-")
    scratch = Path(launch.scratch.name).resolve()
    writable = {root, scratch}
    readable = writable | {Path(directory) for directory in _RUNTIME_DIRS}
    for prefix in (sys.base_prefix, sys.prefix):
        runtime = Path(prefix).resolve()
        if runtime.name and runtime != Path.home():
            readable.add(runtime)
    if node_dir:
        readable.add(Path(node_dir).resolve())
    env.update(HOME=str(scratch), TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch),
               XDG_CACHE_HOME=str(scratch), CI="1", GIT_TERMINAL_PROMPT="0", XCRUN_NO_CACHE="1")

    def subpaths(paths):
        return " ".join("(subpath " + json.dumps(str(path), ensure_ascii=False) + ")" for path in sorted(paths))

    ports = {urlsplit(item.ready).port for item in launch.services if item.ready}
    outbound = "".join(f'(allow network-outbound (remote tcp "localhost:{port}"))' for port in sorted(ports))
    profile = ('(version 1)(allow default)(deny network*)(deny file-write*)(deny file-read-data)'
               '(allow network-bind (local tcp "localhost:*"))'
               '(allow network-inbound (local tcp "localhost:*"))'
               '(allow file-read-data (literal "/") (literal "/private/etc/hosts") (literal "/private/etc/localtime")'
               '(literal "/dev/random") (literal "/dev/urandom") (literal "/dev/null"))'
               f'(allow file-read-data {subpaths(readable)})'
               f'(allow file-write* (literal "/dev/null") {subpaths(writable)})' + outbound)
    return (str(_SANDBOX), "-p", profile, *service.argv)


def _spawn(service, *, launch=None, root=None):
    env = {key: value for key, value in os.environ.items() if key in _ENV_KEYS}
    env["PATH"] = os.pathsep.join(path for path in env.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(path)) or os.defpath
    node_dir = os.getenv("QA_PROJECT_NODE_DIR", "")
    if node_dir:
        if not os.path.isabs(node_dir) or not os.access(Path(node_dir) / "node", os.X_OK):
            raise LaunchError("QA_PROJECT_NODE_DIR must point to an installed Node.js bin directory.")
        env["PATH"] = node_dir + os.pathsep + env["PATH"]
    env["HOST"] = "127.0.0.1"
    try:
        argv = _isolated_service(service, launch, root, env, node_dir) if launch else service.argv
        return subprocess.Popen(argv, cwd=service.cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        raise LaunchError(f"Could not start {service.name}. Check that its local runtime is installed.") from None


def _advance(launch, root):
    for service in launch.services:
        process = launch.processes.get(service.name)
        exit_code = process.poll() if process is not None else None
        if exit_code is not None:
            return LaunchStatus("blocked", note=f"{service.name} stopped with exit code {exit_code}. Check its development command.")
        if service.ready:
            present = _listening(service.ready)
            if present and not _owns_listener(launch, service, service.ready, process):
                return LaunchStatus("blocked", note=f"The readiness port for {service.name} belongs to another local process.")
            if present and _ready(service.ready):
                continue
            if present and process is None:
                return LaunchStatus("starting", note=f"Waiting for {service.name} to be ready.")
        else:
            websites = project_browser.folder_servers(str(root))
            if launch.isolated:
                websites = tuple(site for site in websites if _owns_listener(launch, service, site, process))
            if len(websites) == 1:
                return LaunchStatus("ready", site_url=websites[0])
            if len(websites) > 1:
                return LaunchStatus("blocked", note="Several local websites are running. Declare the test website in qa-pilot.json.")
        if process is None:
            launch.processes[service.name] = _spawn(service, launch=launch, root=root) if launch.isolated else _spawn(service)
        return LaunchStatus("starting", note=f"Waiting for {service.name} to be ready.")
    return LaunchStatus("ready", site_url=launch.website)


def _owns_listener(launch, service, url, process):
    if launch.isolated:
        return process is not None and _listener_in_folder(url, service.cwd, group=process.pid)
    return _listener_in_folder(url, service.cwd)


def _normal_root(root):
    path = Path(root)
    if not path.is_absolute() or not path.is_dir() or path.resolve(strict=True) != path:
        raise LaunchError("Choose a local project source folder before starting its services.")
    return path


def ensure_started(root, project_id, *, isolated=False):
    """Inspect/start services once. Call again while the status is starting."""
    try:
        root = _normal_root(root)
    except (OSError, ValueError, RuntimeError, TypeError):
        return LaunchStatus("blocked", note="Choose a local project source folder before starting its services.")
    with _lock:
        old_root = _project_roots.get(project_id)
        if old_root is not None and old_root != root:
            stop_project(project_id)
        launch = _workspaces.get(root)
        if launch is None:
            if not isolated and not (root / _MANIFEST).exists() and not (root / _MANIFEST).is_symlink():
                websites = project_browser.folder_servers(str(root))
                if len(websites) == 1:
                    return LaunchStatus("ready", site_url=websites[0])
                if len(websites) > 1:
                    return LaunchStatus("blocked", note="Several local websites are running. Declare the test website in qa-pilot.json.")
            try:
                website, services = _plan(root)
            except LaunchError as error:
                return LaunchStatus("blocked", note=str(error))
            launch = _workspaces[root] = _Launch(website, services, isolated=isolated)
        elif isolated != launch.isolated:
            return LaunchStatus("blocked", note="This folder already has a different local startup session.")
        _project_roots[project_id] = root
        launch.projects.add(project_id)
        if launch.status.phase != "blocked":
            try:
                launch.status = _advance(launch, root)
            except LaunchError as error:
                launch.status = LaunchStatus("blocked", note=str(error))
        return launch.status


def ready_site(root, project_id):
    """Return a declared frontend after the project launched or adopted its services."""
    with _lock:
        path = _project_roots.get(project_id)
        launch = _workspaces.get(path)
        if not launch or path != Path(root) or not launch.website or launch.status.phase != "ready":
            return ""
        for service in launch.services:
            process = launch.processes.get(service.name)
            if ((process is not None and process.poll() is not None)
                    or not _listener_in_folder(service.ready, service.cwd) or not _ready(service.ready)):
                return ""
        return launch.website


def isolated_ready_site(root, project_id):
    """Return the website only while the worktree's own loopback services are live."""
    with _lock:
        path = _project_roots.get(project_id)
        launch = _workspaces.get(path)
        if not launch or not launch.isolated or path != Path(root) or launch.status.phase != "ready":
            return ""
        site = launch.status.site_url
        for service in launch.services:
            process = launch.processes.get(service.name)
            ready = service.ready or site
            if (not process or process.poll() is not None or not ready
                    or not _owns_listener(launch, service, ready, process) or not _ready(ready)):
                return ""
        return site


def stop_project(project_id):
    """Stop only processes started by this launcher when no other project uses them."""
    with _lock:
        root = _project_roots.pop(project_id, None)
        if root is None:
            return
        launch = _workspaces[root]
        launch.projects.discard(project_id)
        if launch.projects:
            return
        _workspaces.pop(root)
        for process in reversed(tuple(launch.processes.values())):
            if launch.isolated or process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        if launch.scratch is not None:
            launch.scratch.cleanup()


def stop_all():
    with _lock:
        for project_id in tuple(_project_roots):
            stop_project(project_id)
