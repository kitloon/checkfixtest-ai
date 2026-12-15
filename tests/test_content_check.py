import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.async_api import async_playwright

from backend import content_check, generic_runner
from backend.browser_runner import execute_run


LABEL = 'Send your resume to:'
OLD = [LABEL, 'hr@example.test', '+1 202-555-0102']
NEW = [LABEL, 'team@example.test', '+1 202-555-0116']
REPORT = '可以把这里的' + '\r\n'.join(OLD) + '\r\n\r\n换成\r\n' + '\r\n'.join(NEW) + '？'


def block(lines):
    return '<section><h5>{}</h5><p>{}</p><p>{}</p></section>'.format(*lines)


def test_explicit_labeled_copy_only():
    parse = lambda description, expected='': content_check.report_content_plan(
        [{'description': description, 'expected': expected}], 'http://example.test/')
    plan = parse(REPORT)
    assert plan.label == LABEL and plan.old_text == '\n'.join(OLD) and plan.new_text == '\n'.join(NEW)
    assert parse('Replace ' + '\n'.join(OLD) + ' with ' + '\n'.join(NEW))
    assert parse('把招聘邮箱换成 team@example.test') is None
    assert parse(REPORT, 'The Apply button should open a form') is None
    assert parse('Replace ' + '\n'.join(OLD) + ' with ' + '\n'.join(OLD)) is None


def test_grouped_text_requires_visible_label_and_local_values():
    async def verify():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                page = await browser.new_page()
                cases = [
                    (block(OLD), ['before']),
                    (block(NEW), ['after']),
                    ('<aside>Other email: ' + OLD[1] + '</aside>' + block([LABEL, NEW[1], OLD[2]]), ['partial']),
                    ('<div><section><p>' + LABEL + '</p></section><section>' + ' '.join(OLD[1:]) + '</section></div>', ['partial']),
                    ('<section hidden>' + block(OLD) + '</section>', []),
                    (block(OLD) + block(NEW), ['before', 'after']),
                    (block(OLD).replace('</section>', f'<p>{NEW[1]}</p></section>'), ['ambiguous']),
                ]
                for html, expected in cases:
                    await page.set_content(html)
                    states = await page.get_by_text(LABEL, exact=True).evaluate_all(
                        content_check.BLOCK_STATES, ['\n'.join(OLD), '\n'.join(NEW)])
                    assert states == expected
            finally:
                await browser.close()

    asyncio.run(verify())


@pytest.fixture
def pages():
    state = {'page': block(OLD), 'requests': []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state['requests'].append(self.path)
            if self.path == '/contact':
                body = '<h1>Contact</h1><a href="/career">Career</a>'
            elif self.path == '/career':
                body = state['page']
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(body.encode())

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_wrong_page_recovery_and_retest(pages, monkeypatch):
    base, state = pages

    async def no_model(*args):
        pytest.fail('A literal content comparison must be independent of model availability.')

    monkeypatch.setattr(generic_runner, 'plan_oracle', no_model)
    payload = {'target_url': base + '/', 'start_url': base + '/contact',
               'browser_settings': {'auth_mode': 'none', 'allow_writes': True, 'max_steps': 4},
               'feedback': [{'description': REPORT, 'expected': ''}]}
    result = asyncio.run(execute_run(payload))
    evidence = result['page_search']
    assert evidence['visited'] == [base + '/contact', base + '/career']
    assert evidence['matched_url'] == result['plan']['matched_url'] == base + '/career'
    assert evidence['actual_text'] == '\n'.join(OLD) and evidence['expected_text'] == '\n'.join(NEW)
    assert result['outcome'] == 'reproduced' and result['model_used'] is False
    assert result['steps'][0]['action'] == 'inspect_content'

    state['page'] = block(NEW)
    retest = asyncio.run(execute_run(payload, result['plan']))
    assert retest['outcome'] == 'passed' and retest['page_search']['actual_text'] == '\n'.join(NEW)
    assert retest['page_search']['matched_url'] == base + '/career'

    state['page'] = block([LABEL, NEW[1], OLD[2]])
    partial = asyncio.run(execute_run(payload, result['plan']))
    assert partial['outcome'] == 'inconclusive' and not partial['steps']
    assert 'neither complete version matched' in partial['summary']

    state['page'] = block(OLD) + block(NEW)
    ambiguous = asyncio.run(execute_run(payload))
    assert ambiguous['outcome'] == 'inconclusive' and not ambiguous['page_search']['actual_text']
