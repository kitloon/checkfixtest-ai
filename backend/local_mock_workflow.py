"""Verify the local mock checkout boundary. The browser still chooses the steps."""

import http.client
import json
import os
import re
from urllib.parse import urlsplit

from . import project_browser

HEALTH_PATH = '/demo/api/health'
MEMBERSHIP_CHECKOUT = '/demo/api/checkout'
MOCK_PAYMENT = '/demo/api/mock-payment'
MEMBERSHIP_LIST = '/demo/api/memberships/purchase/list'


def loopback_origin(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == 'http' and parsed.hostname == '127.0.0.1' and parsed.port
                and not parsed.username and not parsed.password):
            return f'http://127.0.0.1:{parsed.port}'
    except ValueError:
        pass
    return ''


def _health(url):
    service = urlsplit(url)
    conn = http.client.HTTPConnection(service.hostname, service.port, timeout=1)
    try:
        conn.request('GET', HEALTH_PATH)
        response = conn.getresponse()
        return response.status == 200 and json.loads(response.read(4096)).get('status') == 'UP'
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _mock_listener(api):
    port = urlsplit(api).port
    listeners = project_browser._inspect(['lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-Fpn'])
    local = []
    pid = ''
    for line in listeners.splitlines():
        if line.startswith('p') and line[1:].isdigit():
            pid = line[1:]
        elif line == f'n127.0.0.1:{port}' and pid:
            local.append(pid)
    if len(set(local)) != 1:
        return False
    command = project_browser._inspect(['ps', '-p', local[0], '-o', 'command=']).split()
    mode = [item for item in command if item.startswith('--demo.payments.mock=')]
    profiles = [item.split('=', 1)[1] for item in command if item.startswith('--spring.profiles.active=')]
    return (mode == ['--demo.payments.mock=true'] and '-Djava.security.manager=DemoNetworkGuard' in command
            and '--demo.notifications.enabled=false' in command and len(profiles) == 1
            and 'local' in profiles[0].split(',') and set(profiles[0].split(',')) <= {'local', 'dev', 'test'})


def configuration(target_url):
    """Return the verified backend origin for the configured local frontend."""
    expected = os.getenv('QA_LOCAL_MOCK_WORKFLOW_ORIGIN', '').rstrip('/')
    api = os.getenv('QA_LOCAL_MOCK_WORKFLOW_API', '').rstrip('/')
    if (not expected or not api or expected != loopback_origin(expected) or api != loopback_origin(api)
            or loopback_origin(target_url) != expected or expected == api):
        return ''
    return api if _mock_listener(api) and _health(api) and _health(expected) else ''


def order_id(value):
    value = str(value)
    return value if re.fullmatch(r'[1-9][0-9]{0,19}', value) else ''
