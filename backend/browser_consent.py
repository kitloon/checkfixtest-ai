"""Dismiss a consent prompt in a test browser without expanding network access."""

import re

from playwright.async_api import TimeoutError as BrowserTimeout


NOTICE = re.compile(
    r"^(?:privacy\s*(?:&|and)\s*cookie notice|cookie (?:notice|consent|preferences|settings)|"
    r"(?:we|this (?:site|website)) use[s]? cookies\b[^\n]{0,160})$", re.I,
)
PREFER = (
    re.compile(r"^(?:(?:reject|decline)(?: all)?\s+(?:(?:optional|non-essential)\s+)?cookies|reject all)$", re.I),
    re.compile(r"^(?:only (?:allow )?(?:essential|necessary)(?: cookies)?|(?:essential|necessary) (?:cookies )?only|"
               r"(?:use|accept|allow) (?:only )?(?:essential|necessary) cookies(?: only)?|continue without accepting)$", re.I),
)
ACCEPT = re.compile(r"^(?:accept(?: all)? cookies|accept all|allow all cookies)$", re.I)
OUTSIDE_CONSENT = re.compile(
    r"\b(?:terms\s*(?:&|and)\s*conditions|terms of (?:service|use)|contract|service agreement|checkout|pay now|buy now)\b", re.I,
)


async def dismiss(page, agent):
    """Return the label used to dismiss one recognizable prompt, if any."""
    from .generic_runner import RunnerFailure, origin

    try:
        if origin(page.url) != agent.project_origin:
            return ''
    except RunnerFailure:
        return ''
    local_checkout = (
        agent.project_origin[1] in {'127.0.0.1', '::1', 'localhost'}
        and agent.review_access and bool(agent.payload.get('source_folder'))
    )
    notice = page.get_by_text(NOTICE).filter(visible=True)
    if await notice.count() != 1:
        return ''

    # Match controls in the notice's own surface. Never scan the entire page for Agree.
    scope = notice
    choice = None
    try:
        notice_title = (await notice.inner_text(timeout=500)).strip()
        for _ in range(4):
            scope = scope.locator('xpath=..')
            tag, role, copy = await scope.evaluate(
                "e => [e.tagName, e.getAttribute('role'), e.innerText]", timeout=500,
            )
            if tag in {'HTML', 'BODY', 'MAIN'}:
                break
            if OUTSIDE_CONSENT.search(copy):
                return ''
            preferences = [scope.get_by_role('button', name=pattern).filter(visible=True) for pattern in PREFER]
            if local_checkout:
                preferences.append(scope.get_by_role('button', name=ACCEPT).filter(visible=True))
                # This local demo gate uses custom text controls; Disagree exits the flow.
                if (notice_title == 'Privacy & Cookie Notice'
                        and await scope.get_by_text('View Privacy Policy', exact=True).filter(visible=True).count() == 1
                        and await scope.get_by_text('Disagree', exact=True).filter(visible=True).count() == 1):
                    preferences.append(scope.get_by_text('Agree', exact=True).filter(visible=True))
            for priority, button in enumerate(preferences):
                if choice and priority >= choice[0]:
                    break
                if await button.count() == 1 and await button.is_enabled(timeout=500):
                    choice = priority, button
                    break
            if tag in {'ASIDE', 'DIALOG', 'SECTION'} or role in {'alertdialog', 'dialog'}:
                break
        if not choice:
            return ''
        button = choice[1]
        label = await button.evaluate("e => (e.getAttribute('aria-label') || e.innerText).trim()", timeout=500)
        await button.click(timeout=3000)
        await notice.wait_for(state='hidden', timeout=3000)
        return label
    except BrowserTimeout:
        return ''
