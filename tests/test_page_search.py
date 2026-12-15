"""Browser coverage for discovering the right public page for a reported content change."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

from backend.generic_runner import AgentBrowser
from backend.page_search import find_page


@contextmanager
def website(pages):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def serve(self):
            requests.append((self.command, self.path))
            body = pages.get(self.path)
            if isinstance(body, tuple):
                self.send_response(302)
                self.send_header("Location", body[0])
                body = ""
            else:
                self.send_response(200 if body is not None else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((body or "").encode())

        do_GET = serve
        do_POST = serve

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


async def search(base, *, allowed=(), budget=12, replay_url=None):
    agent = AgentBrowser({"target_url": base, "browser_settings": {
        "target_url": base, "max_steps": budget, "allow_writes": True,
        "timeout_seconds": 60, "allowed_origins": list(allowed)}})
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(service_workers="block")
        await context.route("**/*", agent.route)
        await context.route_web_socket("**/*", agent.route_socket)
        page = await context.new_page()
        await page.goto(base + "/contact")

        async def match(current):
            text = "Send your resume to hr@example.test"
            if await current.get_by_text(text, exact=True).count():
                return {"found": text}

        try:
            result = await find_page(page, agent, "Send your resume to hr@example.test", match, replay_url=replay_url)
            assert not agent.approval_origin
            return result
        finally:
            await browser.close()


def test_recovers_after_wrong_page_and_broken_candidate():
    with website({
        "/contact": '<a href="/unrelated">Hotels</a><a href="/career-fair">Careers</a><a href="/company">Company</a>',
        "/company": '<a href="/contact">Contact</a><a href="/careers">Career</a>',
        "/careers": "<p>Send your resume to hr@example.test</p>",
    }) as (base, requests):
        result = asyncio.run(search(base))
    paths = [urlsplit(url).path for url in result["visited"]]
    assert paths[:2] == ["/contact", "/career-fair"]
    assert len(paths) == len(set(paths))
    assert paths[-1] == "/careers"
    assert result["url"] == base + "/careers", (result, requests)
    assert result["evidence"] == {"found": "Send your resume to hr@example.test"}
    assert ("GET", "/company") in requests


def test_search_ignores_external_action_hidden_and_secret_links_and_blocks_writes():
    with website({"/public": "<p>External</p>"}) as (outside, external_requests):
        with website({
            "/contact": f"""
                <a href="{outside}/public">Jobs elsewhere</a>
                <a href="/logout">Sign out</a><a href="/jobs?token=private">Jobs</a>
                <a href="/hidden" hidden>Jobs</a><a href="/jobs-redirect">Jobs</a>
                <a href="/careers">Careers</a>
            """,
            "/jobs-redirect": (outside + "/public",),
            "/careers": """<script>fetch('/background-write',{method:'POST'}).catch(()=>{})</script>
                <p>Send your resume to hr@example.test</p>"""
        }) as (base, requests):
            result = asyncio.run(search(base, allowed=[outside]))
    assert result["url"] == base + "/careers", (result, requests)
    assert result["visited"] == [base + "/contact", base + "/jobs-redirect", base + "/careers"]
    assert not external_requests
    assert not any(method == "POST" or path in {"/logout", "/hidden", "/jobs?token=private"}
                   for method, path in requests)


@pytest.mark.parametrize("mode", ["limited", "exhausted", "replay"])
def test_reports_specific_search_limits_and_replays_only_previous_page(mode):
    pages = {"/contact": '<a href="/career">Career</a>', "/career": '<a href="/contact">Back</a>',
             "/baseline": "<p>Vacancy closed</p>"}
    with website(pages) as (base, requests):
        replay_url = base + "/baseline" if mode == "replay" else None
        result = asyncio.run(search(base, budget=1 if mode == "limited" else 4, replay_url=replay_url))
    assert result["evidence"] is None
    assert result["url"] == ""
    expected = {"limited": "page limit", "exhausted": "available public pages", "replay": "previously matched page"}
    assert expected[mode] in result["reason"]
    if mode == "replay":
        assert result["visited"] == [replay_url]
        assert ("GET", "/career") not in requests


def test_generic_test_uses_explicit_page_name_and_replays_same_page(monkeypatch):
    from backend import generic_runner as runner
    from backend.browser_runner import execute_run

    description = "On the Careers page, click Details. It shows Closed."
    expected = "It should show Open."
    model_observations = []

    async def oracle(_payload, observation):
        model_observations.append(observation)
        assert observation["url"].endswith("/join-us")
        return runner.Oracle(supported=True, reason="Check the availability after clicking Details.",
                             expected=runner.Assertion(kind="text_visible", value="Open", source_quote=expected),
                             bug=runner.Assertion(kind="text_visible", value="Closed", source_quote=description))

    async def decide(_payload, _oracle, observation, history):
        if history:
            return runner.Decision(action="finish")
        button = next(c for c in observation["controls"] if c["name"] == "Details")
        return runner.Decision(action="click", target=button["id"])

    monkeypatch.setattr(runner, "plan_oracle", oracle)
    monkeypatch.setattr(runner, "next_decision", decide)
    pages = {"/contact": '<h1>Contact</h1><a href="/join-us">Careers</a>',
             "/join-us": """<h1>Careers</h1><p id="state"></p>
                 <button onclick="document.querySelector('#state').textContent='Closed'">Details</button>"""}
    with website(pages) as (base, requests):
        payload = {"target_url": base + "/", "start_url": base + "/contact",
                   "browser_settings": {"target_url": base + "/", "auth_mode": "none"},
                   "feedback": [{"description": description, "expected": expected}]}
        first = asyncio.run(execute_run(payload))
        assert first["outcome"] == "reproduced", first["summary"]
        assert first["page_search"]["visited"] == [base + "/contact", base + "/join-us"]
        assert first["plan"]["target_url"] == base + "/contact"
        assert first["plan"]["matched_page_url"] == base + "/join-us"
        pages["/join-us"] = pages["/join-us"].replace("Closed", "Open")
        pages["/contact"] = '<a href="/other-page">Careers</a>'
        pages["/other-page"] = pages["/join-us"]
        requests.clear()
        second = asyncio.run(execute_run(payload, first["plan"]))
        assert second["outcome"] == "passed", second["summary"]
        assert second["page_search"]["visited"] == [base + "/join-us"]
        assert ("GET", "/other-page") not in requests
        assert len(model_observations) == 1
        pages["/join-us"] = "<h1>Different page</h1>"
        third = asyncio.run(execute_run(payload, first["plan"]))
        assert third["outcome"] == "inconclusive"
        assert third["page_search"]["matched_url"] == ""
        assert ("GET", "/other-page") not in requests


@pytest.mark.parametrize("label,kind", [("Benefits", "disclosure"), ("Vacancies", "tab"), ("Team", "link")])
def test_codex_requested_click_records_real_state_without_another_model(monkeypatch, label, kind):
    from backend import generic_runner
    from backend.browser_runner import execute_run

    def unexpected(*args):
        pytest.fail("Codex-requested browser evidence must not call a second provider")

    monkeypatch.setattr(generic_runner, "plan_oracle", unexpected)
    monkeypatch.setattr(generic_runner, "next_decision", unexpected)
    with website({"/contact": """<details><summary>Benefits</summary>Health coverage</details>
        <button type="button" role="tab" aria-controls="panel" aria-selected="false"
            onclick="this.setAttribute('aria-selected','true');document.querySelector('#panel').hidden=false">Vacancies</button>
        <section id="panel" hidden>Open positions</section><a href="/team">Team</a>""",
                  "/team": "<h1>Our team</h1>"}) as (base, _requests):
        result = asyncio.run(execute_run({
            "target_url": base, "start_url": base + "/contact", "codex_browser_reason": "Verify reported UI",
            "browser_settings": {"target_url": base, "auth_mode":"none", "allow_writes":True},
            "feedback": [{"description": f'Click "{label}". The result does not show.', "expected": "Show details"}],
        }))
    assert result["outcome"] == "inconclusive" and not result["model_used"]
    clicked = next(step for step in result["steps"] if step["action"] == "click")
    assert clicked["kind"] == kind and clicked["completed"]
    assert clicked["observation_complete"]
    if kind == "link":
        assert clicked["page_after"] == base + "/team"
    else:
        assert clicked["before"] != clicked["after"]
        expected_text = "Health coverage" if kind == "disclosure" else "Open positions"
        assert expected_text in clicked["visible_text_after"]
        assert expected_text in clicked["after"]["visible_text"]
    assert [shot["name"] for shot in result["screenshots"]][-2:] == ["before-click.png", "after-click.png"]


def test_codex_browser_ignores_transactional_or_external_actions_even_when_project_allows_them():
    from backend.browser_runner import execute_run

    with website({"/account": "external"}) as (external, external_requests):
        with website({"/start": f"""<a href="{external}/account">More</a>
            <form method="post" action="/write"><button>Submit</button></form>
            <script>fetch('/background',{{method:'POST'}}).catch(()=>{{}})</script>"""}) as (base, requests):
            for description in ['Click "More".', 'Click "Submit".']:
                result = asyncio.run(execute_run({
                    "target_url": base, "start_url": base + "/start", "codex_browser_reason": "Verify",
                    "browser_settings": {"target_url": base, "auth_mode":"none", "allow_writes":True, "allowed_origins":[external]},
                    "feedback": [{"description": description, "expected":"Continue"}],
                }))
                assert not any(step["action"] == "click" for step in result["steps"])
        assert not external_requests
        assert not any(method == "POST" for method, path in requests)
