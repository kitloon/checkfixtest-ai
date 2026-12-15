"""Read the declared destination of a reported footer link, without following it."""

import re
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field


class LinkPlan(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    schema_version: Literal[2] = 2
    check_kind: Literal['link_destination'] = 'link_destination'
    target_url: str
    name: str = Field(min_length=1, max_length=120)
    expected_url: str = Field(min_length=1, max_length=1800)


SOCIAL_NAMES = {
    'Instagram': r'(?:instagram|ig)',
    'Facebook': r'(?:facebook|fb)',
    'WhatsApp': r'whatsapp',
    'LinkedIn': r'linkedin',
    'YouTube': r'youtube',
    'TikTok': r'tiktok',
}
URL = re.compile(r'https?://[^\s<>"“”。，、]+', re.I)
WRONG_LINK = re.compile(r'(?:wrong|incorrect|mismatch|misdirect|points? to the wrong|错|不对|不符)', re.I)
EXPECTED_LINK = re.compile(
    r'(?:(?:it |the link )?(?:should|must|is (?:expected|supposed) to)\s+(?:link|point|go|navigate|lead|open|redirect)(?:\s+to)?'
    r'|(?:应该|应当|预期)(?:要)?\s*(?:link|指向|链接|前往|跳转|打开)\s*(?:去|到|至|to)?'
    r'|(?:expected (?:url|destination)|预期网址)\s*[:：])?\s*', re.I)


def public_link_url(value, cleaned):
    """Compare only literal public destinations, with optional language parameters."""
    if not value or len(value) > 1800 or cleaned != value or '[REDACTED]' in value:
        return False
    try:
        parts = urlsplit(value)
        return bool(parts.scheme in {'https', 'http'} and parts.hostname and not parts.username
                    and not parts.password and not parts.fragment and not re.search(r'[\s\\\x00-\x1f]', value)
                    and all(key.lower() in {'hl', 'lang', 'locale'} and re.fullmatch(r'[a-zA-Z-]{1,20}', val)
                            for key, val in parse_qsl(parts.query, keep_blank_values=True)))
    except ValueError:
        return False


def report_link_plan(feedback, target):
    if len(feedback) != 1:
        return None
    report = feedback[0]
    description = URL.sub('', report.get('description') or '')
    expected = (report.get('expected') or '').strip()
    if not (re.search(r'\bfooter\b|页脚|頁尾|頁腳', description, re.I)
            and re.search(r'\blink\b|\bhref\b|链接|連結|网址', description, re.I)
            and WRONG_LINK.search(description)):
        return None
    urls = list(URL.finditer(expected))
    if len(urls) != 1:
        return None
    url = urls[0]
    if not EXPECTED_LINK.fullmatch(expected[:url.start()].strip()) or expected[url.end():].strip(' 。') != '':
        return None
    names = [name for name, pattern in SOCIAL_NAMES.items() if re.search(r'(?<![a-z0-9])'+pattern+r'(?![a-z0-9])', description, re.I)]
    if not names:
        names = re.findall(r'["“]([^"“”\n]{1,120})["”]', description)
    # A final period may be prose punctuation or part of the destination.
    if len(names) != 1 or len(url.group()) > 1800 or url.group().endswith('.'):
        return None
    return LinkPlan(target_url=target, name=names[0], expected_url=url.group())


async def inspect_link(page, agent, plan, sanitize):
    name = plan.name
    label = 'Footer · ' + name
    pattern = re.compile(r'(?<![a-z0-9])' + SOCIAL_NAMES.get(name, re.escape(name)) + r'(?![a-z0-9])', re.I)
    links = page.locator('footer, [role="contentinfo"]').get_by_role('link', name=pattern)
    count = await links.count()
    if count != 1:
        message = 'No matching link was found.' if count == 0 else 'Multiple matching links were found.'
        return agent.result(label + '. ' + message + ' The destination could not be verified.', plan)
    link = links.first
    if not await link.is_visible():
        return agent.result(label + '. The matching link was not visible.',plan)
    # The DOM resolves relative hrefs, default ports and equivalent URL spellings consistently.
    values = await link.evaluate("""(el, expected) => {
      if (!el.matches('a[href]')) return null;
      try { return [new URL(expected).href, el.href]; } catch { return null; }
    }""",plan.expected_url)
    if not values or not all(public_link_url(value,sanitize(value)) for value in values):
        return agent.result(label + '. A public link destination could not be safely recorded.',plan)
    expected, actual = values
    agent.steps.append({'action':'inspect_link','label':label,'expected_url':expected,'actual_url':actual})
    await agent.capture(page,'result.png')
    matched = expected == actual
    message = ' has the expected destination.' if matched else ' points to the wrong destination.'
    return agent.result(label + message + ' Expected: ' + expected + ' Actual: ' + actual + '.',
                        plan, 'passed' if matched else 'reproduced')
