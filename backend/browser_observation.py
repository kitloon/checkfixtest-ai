"""Collect ordinary UI evidence requested by a Codex review without a model-driven action loop."""
import re
from urllib.parse import urldefrag, urlsplit

from playwright.async_api import Error as BrowserError

from . import page_search

CLICK = r"(?:\b(?:click(?:ed|ing)?|tap(?:ped|ping)?|expand(?:ed)?|select(?:ed)?)\s+(?:on\s+)?(?:the\s+)?|(?:点击|點擊|展开|展開|切换到|切換到)\s*)"
QUOTED = re.compile(CLICK + r"""["'“‘「『]([^"'“”‘’「」『』\n]{1,100})["'”’」』]""", re.I)
NEGATED = re.compile(r"(?:\b(?:never|don't|do not|avoid)\s+(?:click|tap|expand|select)|(?:不要|勿|别|別)\s*(?:点击|點擊|展开|展開))", re.I)
TRANSACTION = re.compile(r"\b(?:pay|buy|submit|send|save|apply|book|accept|approve|transfer|subscribe|remove|confirm|activate|enroll)\b|付款|购买|購買|提交|发送|發送|删除|刪除|注销|註銷|同意|确认|確認", re.I)
WIDGETS = "details > summary, [role=tab][aria-controls], button[aria-expanded][aria-controls], a[href]"
WIDGET = """el => {
    const shown = node => !!node && !!node.getClientRects().length
        && getComputedStyle(node).visibility === 'visible' && !node.closest('[inert],[aria-hidden="true"]');
    if (!shown(el) || el.matches(':disabled,[aria-disabled=true]')) return null;
    const labelled = (el.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean)
        .map(id => document.getElementById(id)?.innerText || '').join(' ').trim();
    const label = (el.getAttribute('aria-label') || labelled || el.innerText || el.querySelector('img')?.alt || '').trim();
    if (!label || label.length > 100) return null;
    if (el.matches('summary')) return {label, kind:'disclosure', expanded:el.parentElement.open};
    if (el.matches('a[href]')) {
        if (el.hasAttribute('download') || (el.target && !['_self', '_blank'].includes(el.target.toLowerCase()))) return null;
        return {label, kind:'link', destination:el.href, target:el.target};
    }
    if (el.form && el.type === 'submit') return null;
    const panel = document.getElementById(el.getAttribute('aria-controls'));
    if (!panel) return null;
    return {label, kind:el.matches('[role=tab]') ? 'tab' : 'disclosure',
            selected:el.getAttribute('aria-selected'), expanded:el.getAttribute('aria-expanded'),
            panel_visible:shown(panel)};
}"""
PANEL_TEXT = """el => {
    const panel = el.matches('summary') ? el.parentElement : document.getElementById(el.getAttribute('aria-controls'));
    return panel && panel.getClientRects().length && getComputedStyle(panel).visibility === 'visible'
        ? panel.innerText.slice(0, 1500) : '';
}"""


def requested(label, description, project_views=False):
    prohibited = page_search.PROJECT_ACTION if project_views else page_search.ACTION
    if prohibited.search(label) or TRANSACTION.search(label):
        return False
    quoted = QUOTED.findall(description)
    if quoted:
        return len(quoted) == 1 and quoted[0].casefold() == label.casefold()
    return bool(re.search(CLICK + re.escape(label) + r"(?=$|[\s.,!?，。！？])", description, re.I))


async def matching_widgets(page, description, project_views=False):
    widgets = await page.locator(WIDGETS).evaluate_all(f"els => els.map({WIDGET})")
    return [(i, info) for i, info in enumerate(widgets) if info and requested(info["label"], description, project_views)]


async def inspect(page, agent):
    from .generic_runner import origin, safe_url

    project_views = agent.follow_public_links
    feedback = agent.payload.get("feedback", [])
    description = feedback[0]["description"] if len(feedback) == 1 else ""
    page_name = page_search.reported_page_name(feedback)
    can_click = bool(re.search(CLICK, description, re.I)) and not NEGATED.search(description)
    label = QUOTED.search(description) if can_click else None

    async def match(candidate):
        if page_name:
            return await page_search.named_page_matches(candidate, page_name)
        return bool(await matching_widgets(candidate, description, project_views))

    if page_name or (label and requested(label[1], description, project_views)):
        found = await page_search.find_page(page, agent, page_name or label[1], match)
        agent.page_search = {"visited": found["visited"], "matched_url": found["url"], "reason": found["reason"]}
        if not found["url"]:
            return agent.result(found["reason"])

    observed = await agent.observe(page)
    step = {"action": "observe_page", "page": observed["url"], "title": (await page.title())[:200],
            "visible_text": observed["text"][:2000]}
    agent.steps.append(step)
    message = "Recorded the page and its visible text. The reported interaction remains unverified."
    if not can_click:
        return agent.result(message)

    matches = await matching_widgets(page, description, project_views)
    if len(matches) != 1:
        return agent.result("No single reported tab, disclosure or link could be identified. " + message)
    index, before = matches[0]
    handle = await page.locator(WIDGETS).nth(index).element_handle()
    if not handle or await handle.evaluate(WIDGET) != before:
        return agent.result("The reported control changed before it could be checked.")
    external = False
    if before["kind"] == "link":
        destination = before["destination"]
        external = agent.public_destination(destination) and origin(page.url) == agent.project_origin
        if not external and (not page_search.view_path(agent, destination, document=True)
                or safe_url(destination, agent.credentials) != destination or not agent.permitted(destination)):
            return agent.result("The link points outside the allowed public pages. It was not opened.")

    await agent.capture(page, "before-click.png")
    click = {"action": "click", "kind": before["kind"], "label": before["label"], "before": before,
             "page_before": observed["url"], "completed": False}
    if before["kind"] != "link":
        click["before"]["visible_text"] = await handle.evaluate(PANEL_TEXT)
    agent.steps.append(click)
    try:
        if external:
            if not await agent.follow_link(page, handle):
                return agent.result("The reported external link changed before it could be opened.")
        else:
            if before["kind"] == "link" and before["target"].lower() == "_blank":
                await handle.evaluate("a => a.target = '_self'")
            await handle.click(timeout=3000)
        click["completed"] = True
        try:
            await page.wait_for_load_state("networkidle", timeout=1500)
        except BrowserError:
            pass
        current = agent.observed_url(page)
        if external and (not agent.public_result or urldefrag(page.url).url != agent.public_result[0]):
            return agent.result("The reported link was clicked, but no navigation to its external destination was observed.")
        if not external and (not agent.permitted(page.url) or not page_search.view_path(agent, page.url, document=True)):
            return agent.result("The click did not reach an allowed test page.")
        click["page_after"] = current
        click["visible_text_after"] = (await agent.observe(page))["text"][:2000]
        if before["kind"] == "link":
            click["after"] = {"title": (await page.title())[:200], "page": current}
        else:
            states = await matching_widgets(page, description, project_views)
            click["after"] = states[0][1] if len(states) == 1 else {"visible_unique_control": False}
            if len(states) == 1:
                click["after"]["visible_text"] = await page.locator(WIDGETS).nth(states[0][0]).evaluate(PANEL_TEXT)
        await agent.capture(page, "after-click.png")
    except BrowserError:
        if agent.public_error:
            return agent.result(agent.public_error)
        return agent.result("The reported control was found, but the browser could not verify its click result.")
    if agent.blocked or agent.blocked_mutation:
        return agent.result("The reported control was clicked. A request was blocked by the test website permissions.")
    if before["kind"] == "link":
        outcome = (f"The public destination was {current}. Its HTTP response was inspected without running external scripts."
                   if external else f"The browser was on {urlsplit(current).path} after the click.")
    else:
        outcome = "The control state changed." if before != click["after"] else "The visible control state stayed the same."
    click["observation_complete"] = True
    return agent.result(f'Clicked “{before["label"]}”. {outcome} The before and after observations are available for review.')
