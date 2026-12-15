"""Credential-free document inspection for a public link selected on the project page."""
import http.client
import re
import socket
import ssl
import time
from contextlib import ExitStack
from html import escape
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from .browser_runner import RunnerFailure
from .page_search import ACTION, PRIVATE_QUERY
from .report_delivery import _public_ip


def ordinary_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        path = unquote(parts.path)
        if (len(url) > 1800 or parts.scheme not in {'http', 'https'} or not host or parts.username is not None
                or parts.password is not None or parts.port not in {None, 80 if parts.scheme == 'http' else 443}
                or re.search(r'[\s\\\x00-\x1f]', url) or not host.isascii()
                or ACTION.search(path) or re.search(r'(?:^|/)(?:api|graphql|\.well-known)(?:/|$)', path, re.I)):
            return False
        return all(not PRIVATE_QUERY.search(key) and not ACTION.search(key) and not ACTION.search(value)
                   for key, value in parse_qsl(parts.query, keep_blank_values=True))
    except (ValueError, TypeError):
        return False


class DocumentText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.in_title = False
        self.title = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'noscript', 'template'}:
            self.hidden += 1
        elif tag == 'title':
            self.in_title = True

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'noscript', 'template'}:
            self.hidden = max(0, self.hidden - 1)
        elif tag == 'title':
            self.in_title = False

    def handle_data(self, data):
        if not self.hidden and data.strip():
            (self.title if self.in_title else self.text).append(data.strip())


def read_document(url, allowed):
    """Fetch only the selected document. Pin each hop to its validated public address."""
    deadline = time.monotonic() + 12
    for _ in range(6):
        if time.monotonic() >= deadline:
            raise RunnerFailure('Timed out following the public link.')
        if not ordinary_url(url) or not allowed(url):
            raise RunnerFailure('The link leads to a protected destination.')
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            if not addresses or not all(_public_ip(info[4][0]) for info in addresses):
                raise RunnerFailure('The link resolves to a private or protected address.')
            family, socktype, protocol, _, address = addresses[0]
            with ExitStack() as stack:
                sock = stack.enter_context(socket.socket(family, socktype, protocol))
                sock.settimeout(6)
                sock.connect(address)
                if parts.scheme == 'https':
                    sock = stack.enter_context(ssl.create_default_context().wrap_socket(sock, server_hostname=host))
                connection = http.client.HTTPConnection(host, port, timeout=6)
                connection.sock = sock
                stack.callback(connection.close)
                target = parts.path or '/'
                if parts.query:
                    target += '?' + parts.query
                connection.request('GET', target, headers={'Accept': 'text/html, text/plain', 'Connection': 'close'})
                response = connection.getresponse()
                if response.status in {301, 302, 303, 307, 308} and response.getheader('Location'):
                    url = urljoin(url, response.getheader('Location'))
                    continue
                parser = DocumentText()
                mime = response.headers.get_content_type()
                if mime in {'text/html', 'text/plain', 'application/xhtml+xml'}:
                    data = bytearray()
                    while len(data) < 256 * 1024 and not response.isclosed():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise RunnerFailure('Timed out reading the public link.')
                        sock.settimeout(min(6, remaining))
                        chunk = response.read1(min(16384, 256 * 1024 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                    body = data.decode(response.headers.get_content_charset() or 'utf-8', errors='replace')
                    if mime == 'text/plain':
                        parser.text.append(body)
                    else:
                        parser.feed(body)
                title = ' '.join(parser.title)[:300]
                content = ' '.join(parser.text)[:18000]
                return url, response.status, f'<!DOCTYPE html><meta charset="utf-8"><title>{escape(title)}</title><p>{escape(content)}</p>'
        except (OSError, LookupError, UnicodeError, http.client.HTTPException) as exc:
            raise RunnerFailure('The public link could not be loaded.') from exc
    raise RunnerFailure('The public link exceeded the redirect limit.')
