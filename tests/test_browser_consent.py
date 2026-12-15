import asyncio
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright

from backend.browser_consent import dismiss


LOCAL = 'http://127.0.0.1:5173/'
DEMO_NOTICE = '''
  <uni-view id="notice">
    <uni-text>Privacy &amp; Cookie Notice</uni-text>
    <uni-view><uni-text>View Privacy Policy</uni-text></uni-view>
    <uni-view>
      <uni-view onclick="showMemberPage()"><uni-text>Agree</uni-text></uni-view>
      <uni-view><uni-text>Disagree</uni-text></uni-view>
    </uni-view>
  </uni-view>
'''


def check_notice(html, *, authorized=True, url=LOCAL):
    async def inspect():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            page = await browser.new_page()
            await page.route(url, lambda route: route.fulfill(content_type='text/html', body=html + '''
                <p hidden id="membership">Membership</p>
                <script>
                function showMemberPage() {
                    document.getElementById('notice').remove();
                    document.getElementById('membership').hidden = false;
                }
                </script>
            '''))
            await page.goto(url)
            host = '127.0.0.1' if url == LOCAL else 'qa.example.test'
            agent = SimpleNamespace(project_origin=('http', host, 5173),
                                    review_access=authorized, payload={'source_folder': '/project'})
            return await dismiss(page, agent), await page.locator('#membership').is_visible()

    return asyncio.run(inspect())


def test_prefers_scoped_cookie_rejection_and_ignores_unrelated_footer_terms():
    assert check_notice('''
        <aside id="notice"><h2>We use cookies to improve this site.</h2>
        <button onclick="throw new Error('Do not opt in')">Accept all</button>
        <button onclick="showMemberPage()">Reject all</button></aside>
        <footer>Terms of service</footer>
    ''') == ('Reject all', True)


def test_dismisses_local_demo_privacy_notice_with_custom_text_controls():
    assert check_notice(DEMO_NOTICE) == ('Agree', True)


@pytest.mark.parametrize('authorized,url', [(False, LOCAL), (True, 'http://qa.example.test:5173/')])
def test_only_accepts_privacy_gate_in_authorized_local_context(authorized, url):
    assert check_notice(DEMO_NOTICE, authorized=authorized, url=url) == ('', False)


def test_does_not_accept_combined_contract_or_find_agree_outside_notice():
    assert check_notice('''
        <section id="notice"><h2>Cookie Consent</h2>
        <p>By proceeding you accept our Terms &amp; Conditions.</p>
        <button onclick="showMemberPage()">Accept all</button></section>
    ''') == ('', False)
    assert check_notice('''
        <section id="notice"><h2>Cookie Notice</h2><p>No consent action here.</p></section>
        <button onclick="showMemberPage()">Accept all</button>
    ''') == ('', False)
