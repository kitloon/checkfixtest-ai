"""Locate a web server already running from a project's selected source folder."""
import http.client
import ipaddress
import re
import socket
import ssl
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from fastapi import HTTPException

from . import browser_config, source_context


def _inspect(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=2, check=True).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


def _homepage_response(connection):
    try:
        connection.request("HEAD", "/")
        response = connection.getresponse()
        if response.status in (405, 501) or (200 <= response.status < 300 and not response.getheader("Content-Type")):
            connection.close()
            connection.request("GET", "/")
            response = connection.getresponse()
        content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
        return response.status, content_type, response.getheader("Location")
    except (OSError, http.client.HTTPException):
        return None, "", None
    finally:
        connection.close()


def _web_address(url):
    address = urlsplit(url).netloc
    status, content_type, location = _homepage_response(http.client.HTTPConnection(address, timeout=0.5))
    if status in (None, 400, 426):
        # The probe sends no credentials and follows no redirects. The browser still validates TLS.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        status, content_type, location = _homepage_response(http.client.HTTPSConnection(address, timeout=0.5, context=context))
        url = "https://" + address + "/"
    html = content_type in {"text/html", "application/xhtml+xml"}
    if status in (301, 302, 303, 307, 308) and location and (html or not content_type):
        try:
            if urlsplit(urljoin(url, location))[:2] == urlsplit(url)[:2]:
                return url
        except ValueError:
            pass
    # A live API or an error response is insufficient evidence of a website.
    return url if html and status is not None and (200 <= status < 300 or status in (401, 403)) else ""


@lru_cache(maxsize=32)
def _folder_servers(folder, cache_interval):
    # Probe only loopback listeners owned by processes in the selected folder.
    listeners = _inspect(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"])
    addresses = {}
    pid = None
    for line in listeners.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = line[1:]
        elif pid and line.startswith("n"):
            match = re.fullmatch(r"n(127\.0\.0\.1|\[::1\]|\*|0\.0\.0\.0|\[::\]):(\d{1,5})", line)
            if match and 0 < int(match[2]) <= 65535:
                host = "[::1]" if match[1] in ("[::1]", "[::]") else "127.0.0.1"
                addresses.setdefault(pid, set()).add(f"http://{host}:{match[2]}/")
    if not addresses:
        return ()
    cwd = _inspect(["lsof", "-nP", "-a", "-p", ",".join(addresses), "-d", "cwd", "-Fpn"])
    root = Path(folder).resolve()
    candidates = set()
    pid = None
    for line in cwd.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif pid in addresses and line.startswith("n/") and Path(line[1:]).is_relative_to(root):
            candidates.update(addresses[pid])
    if not candidates:
        return ()
    with ThreadPoolExecutor(max_workers=8) as pool:
        return tuple(sorted(filter(None, pool.map(_web_address, candidates))))


def folder_servers(folder):
    if not folder or not Path(folder).is_dir():
        return ()
    return _folder_servers(folder, int(time.monotonic() // 5))


def _validated(value):
    if value:
        try:
            return browser_config.validate_url(value)
        except HTTPException:
            pass
    return ""


def normalize_local_url(target, url):
    """Use one cookie origin when settings name another address of the local listener."""
    if not url:
        return url
    page, alias = urlsplit(target), urlsplit(url)
    if page.hostname not in {"127.0.0.1", "::1"} or (page.scheme, page.port) != (alias.scheme, alias.port):
        return url
    if alias.hostname in {"127.0.0.1", "::1", "localhost"}:
        return urlunsplit(alias._replace(netloc=page.netloc))
    try:
        address = ipaddress.ip_address(alias.hostname)
        if not address.is_private or address.version != ipaddress.ip_address(page.hostname).version:
            return url
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        port = alias.port or (443 if alias.scheme == "https" else 80)
        bindings = {line[1:] for line in _inspect(["lsof", "-nP", f"-i{address.version}TCP:{port}",
                                                    "-sTCP:LISTEN", "-Fn"]).splitlines() if line.startswith("n")}
        # A launcher binds to loopback. Treat this computer's LAN address as an alias
        # unless another listener can serve a different site on the same port.
        loopback = f"127.0.0.1:{port}" if address.version == 4 else f"[::1]:{port}"
        if not bindings or not bindings.issubset({loopback, f"*:{port}", f"0.0.0.0:{port}", f"[::]:{port}"}):
            return url
        # UDP connect selects an interface without sending a packet.
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.connect((str(address), port))
            if ipaddress.ip_address(probe.getsockname()[0]) == address:
                return urlunsplit(alias._replace(netloc=page.netloc))
    except (OSError, ValueError):
        pass
    return url


def project_address(con, pid, settings, reported_pages=()):
    explicit = _validated(settings.get("test_website_url")) if settings.get("configured") else ""
    if explicit:
        return explicit, "explicit"
    folder = source_context.linked_folder(con, pid)
    row = con.execute("SELECT website FROM project WHERE id=?", (pid,)).fetchone()
    website = _validated(row[0]) if row else ""
    saved = _validated(settings["target_url"]) if settings.get("configured") else ""
    if not folder:
        if saved:
            return saved, "saved"
        return (website, "project") if website else ("", "")

    login = settings.get("login_url", "") if settings.get("auth_mode") == "form" else ""
    return folder_address(folder, pid, reported_pages, (website,), (saved,), (login,))


def folder_address(folder, pid, *hints):
    """Find a website proved to be served by this folder; URLs are hints only."""
    from . import project_launch
    managed = project_launch.ready_site(folder, pid)
    if managed:
        return managed, "folder"
    servers = folder_servers(folder)
    if not servers:
        return "", "folder"
    if len(servers) == 1:
        return servers[0], "folder"
    # Use reported or configured URLs only to distinguish servers proven to belong to this folder.
    by_origin = {browser_config.origin(server): server for server in servers}
    for group in hints:
        matches = set()
        for page in group:
            if _validated(page):
                server = by_origin.get(browser_config.origin(page))
                if server:
                    matches.add(server)
                else:
                    matches.update(server for origin, server in by_origin.items()
                                   if browser_config.origin(normalize_local_url(server, page)) == origin)
        if len(matches) == 1:
            return matches.pop(), "folder"
    return "", "folder_ambiguous"
