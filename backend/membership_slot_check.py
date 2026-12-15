"""Check a stated membership-card slot using visible browser evidence."""

import re
from urllib.parse import urljoin, urlsplit

from playwright.async_api import TimeoutError as BrowserTimeout


_ORDINALS = {word: rank for rank, word in enumerate(
    ('first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth'), 1)}
_ORDINALS.update({word: rank for rank, word in enumerate('一二三四五六七八九十', 1)})
_RANK = r'\d{1,2}(?:st|nd|rd|th)?|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth'
_SLOT = re.compile(
    rf'\b(?:card\s+)?slot\s*#?\s*(?P<slot>{_RANK})\b|'
    rf'\b(?P<card>{_RANK})\s+(?:membership\s+)?(?:card|slot)\b|'
    r'第\s*(?P<zh>\d{1,2}|[一二三四五六七八九十])\s*[张張个個]?\s*(?:会员|會員|会籍|會籍)?\s*(?:卡位|卡|slot)', re.I)
_BUY = re.compile(r'\b(?:buy|purchase|add|enable|unlock)\b|购买|購買|买|買|加购|加購|开放|開放|解除.{0,12}(?:限制|上限)', re.I)
_OTHER = re.compile(r'\b(?:refund|cancel|disable|block|redeem|replace|renew|transfer|forbid|should not|must not)\b|退款|取消订单|取消訂單|禁止|不得', re.I)
_MEMBERSHIP = re.compile(r'\bmemberships?\b|会员|會員|会籍|會籍', re.I)
_NAVIGATION = re.compile(r'^(?:membership|memberships|my memberships|会员|會員|我的会员|我的會員)$', re.I)
_VIEW_OWNED = re.compile(r'^(?:view (?:my )?membership cards|查看会员卡|查看會員卡)$', re.I)
_OPEN_ENTRY = re.compile(r'\b(?:add|choose|select)\s+(?:a\s+)?membership\b|(?:新增|添加|選擇|选择).{0,6}(?:会员|會員|会籍|會籍)', re.I)
_LIMITED = re.compile(r'\b(?:coming soon|unavailable|not available|locked)\b|即将推出|即將推出|暂未开放|暫未開放|不可用', re.I)
_CATALOGUE = re.compile(r'^find the membership for you\.?$|^choose your membership$|^membership plans?$', re.I)
_LOGIN_NOTICE = re.compile(r'^(?:please )?(?:sign|log) in to (?:continue|view|manage|buy|purchase)\b|请先登录|請先登入', re.I)
_PROMOTION = re.compile(r'\b(?:giveaway|offer|promotion|lucky draw|win concert tickets)\b', re.I)
_CLOSE = re.compile(r'^(?:close|dismiss)(?:\s|$)', re.I)
_INTRO_ROUTE = '/demo/welcome'


def _slots(text):
    ranks = set()
    for found in _SLOT.finditer(text):
        word = next(word for word in found.groups() if word).casefold()
        digits = re.match(r'^\d+', word)
        ranks.add(int(digits.group()) if digits else _ORDINALS[word])
    return ranks


def requested_slot(feedback):
    """Recognize a single, explicit request to make a numbered card available."""
    if len(feedback) != 1:
        return None
    report = feedback[0]
    description = str(report.get('description') or '')
    expected = str(report.get('expected') or '')
    request = f'{description}\n{expected}'
    if not _MEMBERSHIP.search(request) or not _BUY.search(request) or _OTHER.search(request):
        return None
    ranks = _slots(request)
    return ranks.pop() if len(ranks) == 1 and 0 not in ranks else None


def _slot_controls(page, slot):
    ordinal = next((word for word, rank in _ORDINALS.items() if word.isascii() and rank == slot), '')
    chinese = next((word for word, rank in _ORDINALS.items() if not word.isascii() and rank == slot), str(slot))
    number = rf'{slot}(?:(?:st|nd|rd|th)\b|\b)'
    ordinal = rf'{number}|{ordinal}\b' if ordinal else number
    return page.get_by_role('button', name=re.compile(
        rf'(?=.*(?:{_MEMBERSHIP.pattern})).*(?:\bslot\s*#?\s*(?:{ordinal})|'
        rf'\b(?:{ordinal})\s+(?:membership\s+)?card\b|'
        rf'第\s*(?:{slot}|{chinese})\s*[张張个個]?\s*(?:会员|會員|会籍|會籍)?\s*(?:卡位|卡))', re.I)).filter(visible=True)


def _membership_entry(page):
    semantic = page.get_by_role('tab', name=_NAVIGATION).or_(page.get_by_role('link', name=_NAVIGATION))
    tab = page.locator('.u-tabbar-item').filter(has=page.get_by_text(_NAVIGATION, exact=True))
    return semantic.or_(tab).or_(page.get_by_role('button', name=_NAVIGATION)).filter(visible=True)


async def _close_onboarding(page, agent):
    # UniApp's optional first-launch presentation has a dedicated visible close affordance.
    startup = page.locator('.startup-root').filter(visible=True)
    close = startup.locator('.startup-root__close').filter(visible=True)
    count = await close.count()
    if count == 1:
        await close.click(timeout=2500)
        agent.steps.append({'action': 'close_onboarding', 'description': 'Closed the visible startup introduction.', 'completed': True})
        return

    from .generic_runner import origin

    current, target = urlsplit(page.url), urlsplit(agent.target)
    introduction = (current.path == _INTRO_ROUTE and not current.fragment or
                    current.path in ('', '/') and current.fragment == _INTRO_ROUTE)
    if (count == 0 and introduction and not current.query and await startup.count() == 1
            and agent.project_origin[1] in {'127.0.0.1', '::1', 'localhost'}
            and any(step.get('action') == 'cookie_notice' and step.get('completed') for step in agent.steps)
            and target.path in ('', '/') and not target.fragment and not target.query
            and origin(agent.target) == agent.project_origin and agent.permitted(agent.target, document=True)):
        await page.goto(agent.target, wait_until='domcontentloaded', timeout=7500)
        agent.steps.append({'action': 'reopen_after_consent',
                            'description': 'Reopened the local project after saving the privacy choice.', 'completed': True})


async def _close_promotions(page, agent):
    dialogs = page.get_by_role('dialog', name=_PROMOTION).filter(visible=True)
    for _ in range(2):
        close = dialogs.get_by_role('button', name=_CLOSE).filter(visible=True)
        if await close.count() != 1:
            return
        await close.click(timeout=2000)
        agent.steps.append({'action': 'close_promotion', 'description': 'Closed a visible promotional dialog.', 'completed': True})


async def prepare_after_consent(page, agent):
    """Handle startup chrome before the test chooses any business action."""
    if any(step.get('action') == 'cookie_notice' and step.get('completed') for step in agent.steps):
        next_view = page.locator('.startup-root').filter(visible=True).or_(_membership_entry(page))
        try:
            await next_view.first.wait_for(state='visible', timeout=6500)
        except BrowserTimeout:
            pass
    await _close_onboarding(page, agent)
    try:
        await _membership_entry(page).first.wait_for(state='visible', timeout=3500)
    except BrowserTimeout:
        pass
    await _close_promotions(page, agent)


async def inspect(page, agent, slot):
    from .generic_runner import origin

    async def report(summary, outcome='inconclusive', *, setup=False):
        await agent.capture(page, 'result.png')
        result = agent.result(summary, outcome=outcome)
        if setup:
            result['setup_required'] = True
        return result

    if origin(page.url) != agent.project_origin:
        return await report('The browser is outside the project website. The membership slot could not be checked.')

    controls = _slot_controls(page, slot)
    outside_dialogs = page.locator('body :not([role="dialog"] *, dialog *)')
    catalogue = page.get_by_text(_CATALOGUE).and_(outside_dialogs).filter(visible=True)
    login_notice = page.get_by_text(_LOGIN_NOTICE).and_(outside_dialogs).filter(visible=True)
    # A consent click can hide the notice before the SPA mounts its next view.
    if any(step.get('action') == 'cookie_notice' and step.get('completed') for step in agent.steps):
        next_view = page.locator('.startup-root').filter(visible=True).or_(_membership_entry(page)).or_(controls).or_(catalogue)
        try:
            await next_view.first.wait_for(state='visible', timeout=6500)
        except BrowserTimeout:
            pass
    try:
        await _close_onboarding(page, agent)
    except BrowserTimeout:
        return await report('The browser could not leave the startup introduction.')
    if not await controls.count() and not await catalogue.count():
        navigation = _membership_entry(page)
        try:
            await navigation.first.wait_for(state='visible', timeout=3500)
        except BrowserTimeout:
            if not await navigation.count():
                navigation = page.get_by_role('button', name=_VIEW_OWNED).or_(page.get_by_role('link', name=_VIEW_OWNED)).filter(visible=True)
        if await navigation.count() > 1:
            return await report('Multiple Membership navigation entries were visible. The browser could not choose one reliably.')
        if await navigation.count() == 1:
            entry = navigation.first
            href = await entry.get_attribute('href')
            if href:
                destination = urljoin(page.url, href)
                if origin(destination) != agent.project_origin or not agent.permitted(destination, document=True):
                    return await report('The Membership link is outside the permitted read-only pages.')
            try:
                await _close_promotions(page, agent)
                await entry.click(timeout=3000)
                agent.steps.append({'action': 'open_membership', 'description': 'Opened the visible Membership navigation.', 'completed': True})
            except BrowserTimeout:
                return await report('The Membership navigation was visible but could not be opened.')

    try:
        await controls.or_(catalogue).or_(login_notice).first.wait_for(state='visible', timeout=5500)
    except BrowserTimeout:
        pass

    if origin(page.url) != agent.project_origin:
        return await report('The Membership navigation left the project website.')
    count = await controls.count()
    if count != 1:
        if count > 1:
            return await report(f'Multiple visible controls match membership card slot {slot}.')
        show_sign_in = bool(await login_notice.count()) or (
            bool(await catalogue.count()) and agent.settings.get('auth_mode') == 'none')
        if show_sign_in:
            return await report(f'The browser reached the guest Membership catalogue. Add a test account with {slot - 1} active membership cards to check card slot {slot}.', setup=True)
        if await catalogue.count():
            return await report(f'The Membership catalogue was visible, but it did not show card slot {slot}. Check the test account’s membership state.')
        return await report(f'No unique visible control for membership card slot {slot} was found on the current page.')

    control = controls.first
    visible_text = await control.inner_text()
    name = await control.get_attribute('aria-label') or visible_text
    disabled = not await control.is_enabled()
    limited = _LIMITED.search(f'{name}\n{visible_text}')
    if disabled and limited:
        label = limited.group()
        message = f'Membership card slot {slot} shows “{label}” and is disabled. The purchase entry is blocked.'
        agent.steps.append({'action': 'check_membership_slot', 'description': message, 'completed': True})
        return await report(message, 'reproduced')
    if disabled or limited or not _OPEN_ENTRY.search(name):
        message = f'Membership card slot {slot} was visible, but its purchase entry could not be verified.'
        agent.steps.append({'action': 'check_membership_slot', 'description': message, 'completed': True})
        return await report(message)

    await agent.capture(page, 'membership-slot.png')
    agent.steps.append({'action': 'check_membership_slot', 'description': f'The Add membership control for slot {slot} is enabled.', 'completed': True})
    try:
        await control.click(timeout=3000)
        await catalogue.first.wait_for(state='visible', timeout=3500)
    except BrowserTimeout:
        return await report(f'The Add membership control for slot {slot} was enabled. The plan selection page and purchase were not verified.')
    if origin(page.url) != agent.project_origin:
        return await report(f'Slot {slot} linked outside the project website. The purchase was not verified.')
    agent.steps.append({'action': 'open_membership_plans', 'description': f'Opened membership plan selection from slot {slot}.', 'completed': True})
    return await report(f'Membership card slot {slot} opened plan selection. The purchase itself was not verified.')
