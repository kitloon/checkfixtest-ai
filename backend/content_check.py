"""Verify an explicitly requested copy replacement against the rendered, labeled block."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ContentPlan(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    schema_version: Literal[2] = 2
    check_kind: Literal['content_replacement'] = 'content_replacement'
    target_url: str
    matched_url: str = ''
    label: str = Field(min_length=2, max_length=160)
    old_text: str = Field(min_length=1, max_length=1200)
    new_text: str = Field(min_length=1, max_length=1200)


def report_content_plan(feedback, target):
    if len(feedback) != 1:
        return None
    report = feedback[0]
    description = (report.get('description') or '').strip()
    if len(description) > 3000:
        return None
    # A repeated, explicit label anchors both versions to the same UI element group.
    chinese = re.fullmatch(
        r'(?:请(?:问)?\s*)?(?:可以\s*)?(?:帮我\s*)?把\s*(?:这里的\s*)?(.+?)'
        r'\s*(?:换成|改成|替换为)\s*(.+?)(?:[？?])?', description, re.S)
    english = re.fullmatch(
        r'(?:please\s+)?(?:replace\s+(.+?)\s+with\s+(.+)|change\s+(.+?)\s+to\s*\n(.+))',
        description, re.I | re.S)
    if chinese:
        before, after = chinese.groups()
    elif english:
        before, after = [part for part in english.groups() if part is not None]
    else:
        return None
    old = [line.strip() for line in before.splitlines() if line.strip()]
    new = [line.strip() for line in after.splitlines() if line.strip()]
    if (not 2 <= len(old) <= 8 or not 2 <= len(new) <= 8 or new[0] != old[0]
            or len(old[0]) < 2 or len(old[0]) > 160 or old == new):
        return None
    old_text, new_text = '\n'.join(old), '\n'.join(new)
    if max(len(old_text), len(new_text)) > 1200:
        return None
    # A conflicting expected-outcome field can describe additional requirements.
    expected = ' '.join((report.get('expected') or '').split())
    if expected and expected != ' '.join(new_text.split()):
        return None
    return ContentPlan(target_url=target, label=old[0], old_text=old_text, new_text=new_text)


# Start at each visible label. Keep nearby values inside the same bounded section,
# and never combine a heading from one section with values from another.
BLOCK_STATES = """(labels, versions) => {
  const normalize = value => value.replace(/\\s+/gu, ' ').trim();
  const boundary = 'section,article,aside,header,footer,nav,tr,li,fieldset,address,[role=region]';
  const normalized = versions.map(value => normalize(value));
  const fields = versions.map(value => value.split('\\n').slice(1).map(normalize));
  const states = [];
  for (const label of labels) {
    if (!label.getClientRects().length || getComputedStyle(label).visibility !== 'visible'
        || label.closest('[hidden], [aria-hidden="true"]')) continue;
    let state = 'partial';
    for (let el = label; el && !el.matches('body,html,main,[role=main]'); el = el.parentElement) {
      if (el.querySelector(boundary) || !el.getClientRects().length) break;
      const content = normalize(el.innerText || '');
      if (content.length > 3000) break;
      const contains = value => (' ' + content + ' ').includes(' ' + value + ' ');
      const matches = normalized.map(contains);
      if (matches[0] || matches[1]) {
        const version = matches[0] ? 0 : 1;
        const conflict = fields[1-version].some(value => !fields[version].includes(value) && contains(value));
        state = (matches[0] && matches[1]) || conflict ? 'ambiguous' : matches[0] ? 'before' : 'after';
        break;
      }
      if (el.matches(boundary)) break;
    }
    states.push(state);
  }
  return states;
}"""


async def inspect_content(page, agent, plan, search_text, sanitize):
    from .page_search import find_page
    partial_seen = False

    async def match(candidate):
        nonlocal partial_seen
        labels = candidate.get_by_text(plan.label, exact=True)
        states = await labels.evaluate_all(BLOCK_STATES, [plan.old_text, plan.new_text])
        if not states:
            return None
        if any(state != 'partial' for state in states):
            return {'state': states[0] if len(states) == 1 else 'ambiguous'}
        partial_seen = True
        return None

    found = await find_page(page, agent, search_text, match, replay_url=plan.matched_url or None)
    state = (found['evidence'] or {}).get('state')
    actual = ''
    outcome = 'inconclusive'
    summary = found['reason']
    if state in {'before', 'after'}:
        old = state == 'before'
        actual = plan.old_text if old else plan.new_text
        outcome = 'reproduced' if old else 'passed'
        summary = ('The original wording is still displayed.' if old else 'The requested wording is displayed.')
        plan = plan.model_copy(update={'matched_url': found['url']})
        agent.steps.append({'action': 'inspect_content', 'label': plan.label, 'page_url': found['url'],
                            'expected_text': plan.new_text, 'actual_text': actual})
        await agent.capture(page, 'result.png')
    elif state == 'ambiguous':
        summary = 'Multiple matching versions or labels were visible. The reported block could not be identified uniquely.'
    elif partial_seen:
        summary = 'The label was visible, but neither complete version matched in the same section. ' + summary
    result = agent.result(summary, plan, outcome)
    result['page_search'] = sanitize({'visited': found['visited'], 'matched_url': found['url'] if actual else '',
                                      'reason': summary, 'expected_text': plan.new_text, 'actual_text': actual})
    return result
