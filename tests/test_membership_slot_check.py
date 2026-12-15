"""The numbered-slot check reads browser evidence without submitting an order."""

import asyncio

import pytest
from playwright.async_api import async_playwright

from backend.generic_runner import AgentBrowser
from backend.membership_slot_check import inspect, requested_slot


def test_requested_slot_is_explicit_and_unambiguous():
    assert requested_slot([{'description': '请开放第四张会员卡的购买功能'}]) == 4
    assert requested_slot([{'description': 'Enable the fourth membership card'}]) == 4
    assert requested_slot([{'description': 'Allow purchase in membership card slot 4 or slot 5'}]) is None
    assert requested_slot([{'description': 'Refund the fourth membership card purchase'}]) is None
    assert requested_slot([{'description': 'A member bought 4 memberships'}]) is None


@pytest.mark.parametrize(('cards', 'outcome', 'message', 'setup'), [
    ('<button disabled aria-label="Membership card slot 4 coming soon">Coming Soon</button>',
     'reproduced', 'is disabled', False),
    ('<button aria-label="Add membership in card slot 4" id="entry">Add membership</button>',
     'inconclusive', 'opened plan selection', False),
    ('<p>Find the membership for you.</p><p>Sign in to continue your purchase.</p>',
     'inconclusive', 'guest Membership catalogue', True),
    ('<button disabled aria-label="Membership card slot 4 coming soon">Coming Soon</button>'
     '<button disabled aria-label="Membership card slot 4 unavailable">Unavailable</button>',
     'inconclusive', 'Multiple visible controls', False),
])
def test_membership_slot_uses_visible_navigation_and_control_evidence(cards, outcome, message, setup):
    async def run():
        base = 'http://127.0.0.1:9875'
        agent = AgentBrowser({'browser_settings': {'target_url': base, 'auth_mode': 'none'}})
        intro = '/demo/welcome' if outcome == 'reproduced' else ''
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page()
                requested = []

                async def render(route):
                    requested.append((route.request.method, route.request.url))
                    if intro and route.request.url == base + '/consent-handled':
                        return await route.fulfill(status=200, content_type='text/html', body=f'''
                            <main></main><script>setTimeout(() => location.assign('{intro}'), 300)</script>''')
                    if intro and route.request.url == base + intro:
                        return await route.fulfill(status=200, content_type='text/html',
                                                   body='<main class="startup-root">Welcome slides</main>')
                    await route.fulfill(status=200, content_type='text/html', body=f'''
                        <h1>Home</h1><div class="u-tabbar-item"><span>Membership</span></div>
                        <div role="dialog" aria-label="Membership promotion"
                            style="position:fixed;inset:0;background:white">
                          <h1>Choose your membership</h1>
                          <button onclick="this.parentElement.remove()">Close promotion</button>
                        </div>
                        <main hidden>{cards}</main>
                        <section hidden id="catalogue"><h1>Choose your membership</h1>
                        <button onclick="fetch('/orders', {{method:'POST'}})">Buy Now</button></section>
                        <script>
                        document.querySelector('.u-tabbar-item').onclick = () => {{
                          document.querySelector('main').hidden = false;
                        }};
                        const entry = document.querySelector('#entry');
                        if (entry) entry.onclick = () => {{
                          document.querySelector('main').hidden = true;
                          document.querySelector('#catalogue').hidden = false;
                        }};
                        </script>''')

                await page.route('**/*', render)
                await page.goto(base + ('/consent-handled' if intro else '/'))
                if intro:
                    agent.steps.append({'action': 'cookie_notice', 'completed': True})
                result = await inspect(page, agent, 4)
                assert result['outcome'] == outcome
                assert message in result['summary']
                assert bool(result.get('setup_required')) == setup
                expected_steps = ['close_promotion', 'open_membership']
                if intro:
                    expected_steps = ['cookie_notice', 'reopen_after_consent', *expected_steps]
                assert [step['action'] for step in result['steps'][:len(expected_steps)]] == expected_steps
                assert result['screenshots'][-1]['name'] == 'result.png'
                assert requested == ([('GET', base + '/consent-handled'), ('GET', base + intro)] if intro else []) + [('GET', base + '/')]
            finally:
                await browser.close()

    asyncio.run(run())
