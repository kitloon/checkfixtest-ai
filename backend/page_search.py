"""Locate reported content on public, same-site pages rendered by the test browser."""

import asyncio
import re
import time
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

from playwright.async_api import Error as BrowserError


# Search follows page links only. Account actions can have side effects even via GET.
ACTION = re.compile(
    r"(?:^|[^a-z0-9])(?:admin|auth|login|logout|log[-_ ]?(?:in|out)|sign[-_ ]?(?:in|out|up)|"
    r"register|account|oauth|checkout|payments?|purchase|order|delete|remove|unsubscribe|subscribe|"
    r"cancel|confirm|revoke|redeem|claim|download|export|activate|reset|destroy|execute|add[-_ ]to[-_ ]cart)"
    r"(?:$|[^a-z0-9])", re.I)
PRIVATE_QUERY = re.compile(r"token|session|credential|secret|passw|api.?key|authorization|^(?:auth|code|jwt)$", re.I)
PAGE_PARAMETERS = {"page", "category", "slug", "lang", "locale"}
TOPIC_TERMS = (
    ("career", "careers", "job", "jobs", "hiring", "resume", "résumé", "vacancy", "招聘", "简历", "履歷"),
    ("contact", "contact-us", "enquiry", "联系我们", "聯絡"),
    ("pricing", "price", "plans", "套餐", "价格"),
)
LINKS = """els => els.filter(a => a.getClientRects().length && getComputedStyle(a).visibility === 'visible'
    && !a.closest('[aria-hidden="true"],[inert]') && !a.hasAttribute('download')).slice(0, 300).map(a => ({
        url: a.href, label: (a.getAttribute('aria-label') || a.innerText || a.querySelector('img')?.alt || '').slice(0,180)
    }))"""

# Only treat an explicit page name at the start of a report as a request to test there.
# "Click Continue to open the Payment page" describes an expected destination instead.
NAMED_PAGE = re.compile(
    r"""^(?:(?:on|in|from)\s+(?:the\s+)?["“‘']?([\w][\w &’'-]{0,70}?)["”’']?\s+page\b"""
    r"""|(?:在|进入|打開|打开)\s*[「『“"]?([^,，。:：；;\n]{1,50}?)[」』”"]?\s*(?:页面|頁面))""", re.I)
UNNAMED = {"this", "that", "current", "same", "next", "previous", "reported", "another",
           "此", "本", "这个", "这個", "這個", "该", "該", "当前", "當前", "上个", "這", "这"}


def reported_page_name(feedback):
    names = set()
    for item in feedback:
        found = NAMED_PAGE.match(str(item.get("description") or "").strip())
        if found:
            name = (found.group(1) or found.group(2)).strip()
            if name.casefold() not in UNNAMED and not ACTION.search(name):
                names.add(name)
    return names.pop() if len(names) == 1 else ""


async def named_page_matches(page, name):
    headings = await page.locator("h1:visible,[role=heading][aria-level='1']:visible").all_inner_texts()
    title = await page.title()
    def words(value):
        return re.findall(r"[^\W_]+", value.casefold())

    wanted = words(name)
    if not wanted:
        return False
    for value in [*headings, *re.split(r"\s+[|–—-]\s+|[|]", title)]:
        tokens = words(value)
        if tokens == wanted:
            return True
    return False


def public_path(url, site, *, document):
    try:
        p = urlsplit(url)
        port = p.port or (443 if p.scheme == "https" else 80)
        if ((p.scheme, p.hostname, port) != site or p.username or p.password or len(url) > 1800):
            return ""
        path = unquote(p.path)
        if any(c in path for c in ('\\', '\r', '\n')) or ACTION.search(path):
            return ""
        params = parse_qsl(p.query, keep_blank_values=True)
        if any(PRIVATE_QUERY.search(k) or ACTION.search(k) or ACTION.search(v) for k, v in params):
            return ""
        if document and (any(k.casefold() not in PAGE_PARAMETERS for k, _ in params)
                         or p.fragment.startswith(('/', '!')) or
                         re.search(r"(?:^|/)(?:api|_next|assets|static)(?:/|$)", path, re.I) or
                         re.search(r"\.[a-z0-9]{1,6}$", path, re.I) and
                         not re.search(r"\.(?:html?|php|aspx?)$", path, re.I)):
            return ""
        return urlunsplit((p.scheme, p.netloc, p.path or "/", p.query, ""))
    except (TypeError, ValueError):
        return ""


# A configured test account may read project dashboard and account views.
# Passive checks still skip URLs that imply a state change, download, or credential.
PROJECT_ACTION = re.compile(
    r"(?:^|[^a-z0-9])(?:logout|sign[-_ ]?out|delete|remove|unsubscribe|subscribe|cancel|confirm|"
    r"revoke|redeem|claim|download|export|activate|reset|destroy|execute|purchase|add[-_ ]to[-_ ]cart)"
    r"(?:$|[^a-z0-9])", re.I)


def project_view(url, site, *, document):
    try:
        p = urlsplit(url)
        port = p.port or (443 if p.scheme == "https" else 80)
        path = unquote(p.path)
        if ((p.scheme, p.hostname, port) != site or p.username or p.password or len(url) > 1800
                or any(c in path for c in ('\\', '\r', '\n')) or PROJECT_ACTION.search(path)
                or any(PRIVATE_QUERY.search(k) or PROJECT_ACTION.search(k) or PROJECT_ACTION.search(v)
                       for k, v in parse_qsl(p.query, keep_blank_values=True))):
            return ""
        if document and re.search(r"(?:^|/)(?:api|graphql|_next|assets|static)(?:/|$)", path, re.I):
            return ""
        return urlunsplit((p.scheme, p.netloc, p.path or "/", p.query, p.fragment))
    except (TypeError, ValueError):
        return ""


def view_path(agent, url, *, document):
    from .generic_runner import origin

    site = origin(agent.payload.get("target_url") or agent.target)
    check = project_view if agent.payload.get("follow_public_links") else public_path
    return check(url, site, document=document)


def relevance(label, url, report_words, related_words):
    words = set(re.findall(r"[\w]+", (label + " " + unquote(urlsplit(url).path)).casefold()))
    return 4 * len(words & report_words) + len(words & related_words)


def read_only_policy(agent):
    """Restrict browser requests during page discovery, including redirect hops."""
    def allowed(url, method):
        return method in {"GET", "HEAD"} and bool(view_path(agent, url, document=False))

    return allowed


async def find_page(page, agent, report_text, match, *, replay_url=None):
    """Return matcher evidence and visited pages; only navigate to observed public hrefs or a saved replay page."""
    from .generic_runner import safe_url

    budget = max(1, min(20, int(agent.settings.get("max_steps", 12))))
    # Leave time in the worker's outer deadline for initial sign-in and collecting final evidence.
    deadline = time.monotonic() + min(45, int(agent.settings.get("timeout_seconds", 120)) / 2)
    words = set(re.findall(r"[\w]+", report_text.casefold()))
    related = {term for group in TOPIC_TERMS if any(term in words or
               (not term.isascii() and term in report_text) for term in group) for term in group}
    pending = {}
    visited = []
    unavailable = 0
    outcome = {"visited": visited, "url": "", "evidence": None, "reason": ""}
    prior_policy = agent.search_request_allowed
    prior_blocked = agent.blocked, agent.blocked_mutation

    def candidate(url):
        cleaned = view_path(agent, url, document=True)
        if cleaned and safe_url(cleaned, agent.credentials) == cleaned and agent.permitted(cleaned):
            return cleaned
        return ""

    read_only = read_only_policy(agent)

    def discovery_policy(url, method):
        return read_only(url, method) and (prior_policy is None or prior_policy(url, method))

    agent.search_request_allowed = discovery_policy
    try:
        current = candidate(page.url)
        if not current:
            outcome["reason"] = "The starting page is outside the public website search scope."
            return outcome
        destination = candidate(replay_url) if replay_url else current
        if not destination:
            outcome["reason"] = "The previously verified page is outside the public website search scope."
            return outcome
        pending[destination] = 0
        while pending and len(visited) < budget and time.monotonic() < deadline:
            requested = max(pending, key=pending.get)
            pending.pop(requested)
            visited.append(requested)
            remaining = max(0.01, deadline - time.monotonic())
            try:
                if candidate(page.url) != requested:
                    response = await page.goto(requested, wait_until="domcontentloaded", timeout=min(6000, 1000 * remaining))
                    if response is None or response.status >= 400:
                        unavailable += 1
                        continue
                    # Hydrated pages may render after the load event; bound time spent on busy pages.
                    try:
                        await page.wait_for_load_state("networkidle", timeout=min(1200, 1000 * remaining))
                    except BrowserError:
                        pass
                actual = candidate(page.url)
                if not actual or (actual != requested and (actual in visited or replay_url)):
                    continue
                if actual != requested:
                    if len(visited) >= budget:
                        break
                    visited.append(actual)
                    pending.pop(actual, None)
                evidence = await asyncio.wait_for(match(page), timeout=max(.01, deadline - time.monotonic()))
                if evidence and candidate(page.url) == actual:
                    outcome.update(evidence=evidence, url=actual)
                    return outcome
                if replay_url:
                    break
                for link in await page.locator("a[href]").evaluate_all(LINKS):
                    url = candidate(link["url"])
                    prohibited = PROJECT_ACTION if agent.payload.get("follow_public_links") else ACTION
                    if url and url not in visited and not prohibited.search(link["label"]):
                        rank = relevance(link["label"], url, words, related)
                        pending[url] = max(pending.get(url, rank), rank)
            except BrowserError:
                unavailable += 1
                # Chromium commits its local error page asynchronously after a blocked navigation.
                # Let that commit finish before it can cancel navigation to the next candidate.
                if pending and not page.is_closed():
                    try:
                        await page.wait_for_url("chrome-error://**", wait_until="commit", timeout=400)
                    except BrowserError:
                        pass
                continue
            except asyncio.TimeoutError:
                break
        if replay_url:
            outcome["reason"] = "The content could not be verified on the previously matched page."
        elif time.monotonic() >= deadline:
            outcome["reason"] = "The page search reached its time limit."
        elif pending:
            outcome["reason"] = "The page search reached its page limit."
        else:
            outcome["reason"] = "The reported content was not found on the available public pages."
        if unavailable:
            noun = "page" if unavailable == 1 else "pages"
            outcome["reason"] += f" {unavailable} candidate {noun} could not be checked."
        return outcome
    finally:
        agent.search_request_allowed = prior_policy
        agent.blocked, agent.blocked_mutation = prior_blocked
