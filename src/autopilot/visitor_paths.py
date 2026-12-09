"""A bounded, read-only sample of the routes visitors can take from a business site."""

from __future__ import annotations

import re
from collections import defaultdict
from contextlib import ExitStack
from time import monotonic
from typing import Any
from urllib.parse import unquote, urldefrag, urljoin, urlsplit, urlunsplit

import httpx
from lxml import etree, html

from .config import Config
from .db import DB
from .health import norm, same_site

MAX_PAGES = 14
SECONDS = 9
MAX_BYTES = 2_000_000
ARCHIVE = re.compile(r"/(?:archive[d]?|retired|discontinued)(?:/|$)|\b(?:retired|discontinued) (?:offer|service|class|product)s?\b|^(?:archived|discontinued)[:\s-]|\((?:archived|retired|discontinued)\)", re.I)
ACTION_WORDS = re.compile(r"\b(book|schedule|consultation|appointment|reserve|tour|quote|estimate|contact|inquir\w*|enquir\w*|register|registration|apply|enroll|buy|shop|order|donate|subscribe|join|sign up)\b", re.I)
SKIP = re.compile(r"\.(?:jpg|jpeg|png|gif|webp|svg|pdf|zip|xml|css|js|mp\d|ico)$", re.I)
CONTROL = '//a[@href]|//button[not(ancestor::form or @form)]|//form|//iframe|//*[@role="button" and not(self::a or self::button or ancestor::form)]'
HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:collapse|hidden)|opacity\s*:\s*0(?:\.0*)?)\s*(?:!important\s*)?(?:;|$)", re.I)


def _text(value: str | None, limit: int = 140) -> str:
    normalized = ' '.join((value or '').split())
    return ''.join(c for c in normalized if c.isprintable())[:limit]


def _resolve(base: str, href: str) -> str:
    if any(not c.isprintable() for c in href.strip()):
        return ''
    try:
        url = urljoin(base, href.strip())
        parts = urlsplit(url)
        if parts.scheme in ('http', 'https') and parts.hostname and not parts.username and not parts.password:
            return url
        if parts.scheme in ('mailto', 'tel'):
            return url
    except ValueError:
        pass
    return ''


def _request_key(url: str) -> str:
    """Keep slash and host differences that can actually change the GET response."""
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path or '/', parsed.query, ''))


def _label(el) -> str:
    return _text(el.get('aria-label') or _text(' '.join(el.itertext())) or el.get('value') or el.get('alt') or el.get('title')
                 or ' '.join(el.xpath('.//img/@alt')))


def _label_text(node) -> str:
    # A wrapping label can contain the whole select. Its options aren't part of the label.
    return _text(' '.join(node.xpath('.//text()[not(ancestor::select or ancestor::textarea)]')))


def _aria_name(el, ids) -> str:
    refs = el.get('aria-labelledby', '').split()
    return _text(' '.join(_label_text(ids[key]) for key in refs if key in ids)) or _text(el.get('aria-label'))


def _disabled(el) -> bool:
    if 'disabled' in el.attrib or el.get('aria-disabled') == 'true':
        return True
    ancestors = tuple(el.iterancestors())
    for parent in ancestors:
        if parent.tag == 'fieldset' and 'disabled' in parent.attrib:
            legends = parent.xpath('./legend[1]')
            if not legends or legends[0] not in ancestors:
                return True
    return False


def _form_details(form, controls, ids, labels, base, url, index):
    fields, submits = [], []
    method = form.get('method', 'get').lower()
    target = _resolve(base, form.get('action')) if form.get('action') else url
    for el in controls:
        default_type = 'submit' if el.tag == 'button' else 'text'
        kind = el.get('type', default_type).lower() if el.tag in ('button', 'input') else el.tag
        name = _aria_name(el, ids)
        if kind in ('submit', 'image'):
            destination = _resolve(base, el.get('formaction')) if el.get('formaction') else target
            submits.append(dict(label=name or _label(el) or 'Submit', target=destination,
                                method=el.get('formmethod', method).lower(), disabled=_disabled(el)))
            continue
        if kind in ('hidden', 'button', 'reset') or el.tag == 'button':
            continue
        wrappers = el.xpath('ancestor::label[1]')
        explicit = labels.get(el.get('id'), [])
        label = name or _text(' '.join(explicit)) or (_label_text(wrappers[0]) if wrappers else '')
        label = label or _text(el.get('title') or el.get('placeholder'))
        legend = el.xpath('string(ancestor::fieldset[1]/legend[1])')
        choices = []
        if kind == 'select':
            for option in el.xpath('.//option[not(@disabled or ancestor::optgroup[@disabled])]'):
                text = _text(option.get('label') or option.text_content())
                if text and option.get('value', text) != '':
                    choices.append(text)
        fields.append(dict(label=label, type=kind, required='required' in el.attrib or el.get('aria-required') == 'true',
                           disabled=_disabled(el), legend=_text(legend), options=choices))
    return dict(accessible_name=_aria_name(form, ids) or _text(form.get('title')), method=method,
                submit_label=submits[0]['label'] if submits else '', submit_controls=submits,
                fields=fields, form_index=index)


def _scan(body: str, url: str, verification: str) -> tuple[dict, list[dict]]:
    doc = html.document_fromstring(body)
    for el in doc.xpath('//*[@hidden or @inert or @aria-hidden or @style]|//template|//noscript|//script|//style'):
        if (el.tag in ('template', 'noscript', 'script', 'style') or 'hidden' in el.attrib or 'inert' in el.attrib
                or el.get('aria-hidden', '').lower() == 'true' or HIDDEN.search(el.get('style', ''))):
            if el.getparent() is not None:
                el.drop_tree()
    title = _text(doc.xpath('string(//title)'))
    heading = _text(doc.xpath('string((//h1)[1])'))
    main = doc.xpath('(//main|//*[@role="main"])[1]') or doc.xpath('//body')
    context = _text(' '.join(main[0].itertext()), 420) if main else ''
    page = dict(url=url, title=title, heading=heading, context=context, verification=verification)
    base = _resolve(url, doc.xpath('string((//base[@href])[1]/@href)')) or url
    ids = {el.get('id'): el for el in doc.xpath('//*[@id]')}
    fragments = ids.keys() | set(doc.xpath('//a/@name'))
    labels = defaultdict(list)
    for label in doc.xpath('//label[@for]'):
        labels[label.get('for')].append(_label_text(label))
    form_controls = defaultdict(list)
    for control in doc.xpath('//input|//select|//textarea|//button'):
        if 'form' in control.attrib:
            owner = ids.get(control.get('form'))
        else:
            owner = next(control.iterancestors('form'), None)
        if owner is not None and owner.tag == 'form':
            form_controls[owner].append(control)
    actions = []
    form_index = 0
    controls = doc.xpath(CONTROL)
    for el in controls[:200] + [el for el in controls[200:] if el.tag == 'form']:
        kind = {'a': 'link', 'form': 'form', 'iframe': 'widget'}.get(el.tag, 'button')
        label = _aria_name(el, ids) or _label(el)
        href = el.get('href', '')
        required = 0
        problem = ''
        local = el.xpath('ancestor::*[self::section or self::article or self::fieldset][1]')
        context = _text(' '.join(local[0].itertext()), 180) if local else heading
        details = {}
        if kind == 'form':
            form_index += 1
            details = _form_details(el, form_controls[el], ids, labels, base, url, form_index)
            label = details['accessible_name'] or details['submit_label'] or heading or 'Form'
            href = el.get('action') or url
            required = sum(field['required'] and not field['disabled'] for field in details['fields'])
            context = _text(' '.join([heading, details['submit_label'], *(f['label'] for f in details['fields'])]), 220)
            submits = details['submit_controls']
            if submits and all(button['disabled'] for button in submits):
                problem = 'The submit control is disabled on initial load.'
        elif kind == 'widget':
            label = _text(el.get('title') or el.get('aria-label') or 'Embedded content')
            href = el.get('src', '')
        if not label:
            continue
        region = 'content'
        for parent in el.iterancestors():
            if parent.tag == 'nav' or parent.get('role') == 'navigation':
                region = 'navigation'
                break
            if parent.tag in ('header', 'footer'):
                region = parent.tag
                break
        target = _resolve(base, href) if href else ''
        if kind == 'link' and href.startswith('#') and len(href) > 1 and norm(target) == norm(url):
            if unquote(href[1:]) not in fragments:
                problem = f'No element in the sampled page had the target ID {href[1:]}.'[:200]
        if kind == 'button' and ('disabled' in el.attrib or el.get('aria-disabled') == 'true'):
            problem = 'The button is disabled on initial load.'
        actions.append(dict(label=label, source=url, target=target, kind=kind, region=region, title=title or heading,
                            context=context, verification=verification, status=None, shared=False,
                            required_fields=required, problem=problem, **details))
    return page, actions


# Keep the hydrated DOM and discard controls absent from this viewport's layout. The
# same extractor then names and classifies controls in both rendered and HTTP samples.
_VISIBLE_HTML = '''() => {
  const clone = document.documentElement.cloneNode(true);
  const live = document.documentElement.querySelectorAll('*');
  const copy = clone.querySelectorAll('*');
  for (let i = 0; i < live.length; i++) {
    const el = live[i];
    if (!el.closest('body')) continue;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.opacity === '0' || s.contentVisibility === 'hidden' ||
        (el.matches('a, button, input, select, textarea, form, iframe, [role=button]') &&
          (s.visibility !== 'visible' || (!el.getClientRects().length && s.display !== 'contents')))) {
      copy[i].setAttribute('hidden', '');
    }
  }
  return clone.outerHTML;
}'''


class _Renderer:
    """Render captured HTML with optional Chromium. Only scripts and styles may load."""

    def __init__(self, stack, client, deadline):
        self.stack, self.client, self.deadline = stack, client, deadline
        self.browser = None
        self.available = True

    def sample(self, url: str, body: str) -> str | None:
        if not self.available or monotonic() >= self.deadline:
            return None
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.available = False
            return None
        if self.browser is None:
            try:
                playwright = self.stack.enter_context(sync_playwright())
                self.browser = playwright.chromium.launch(timeout=1800, chromium_sandbox=True)
                self.stack.callback(self.browser.close)
            except (Error, OSError):
                self.available = False
                return None
        with ExitStack() as resources:
            try:
                ctx = self.browser.new_context(viewport={'width': 1280, 'height': 900}, service_workers='block', offline=True)
                resources.callback(ctx.close)
                page = ctx.new_page()
                served = False
                asset_count = 0
                missing_asset = False

                def route(req):
                    nonlocal served, asset_count, missing_asset
                    request = req.request
                    if request.method == 'GET' and request.resource_type == 'document' and not served and norm(request.url) == norm(url):
                        served = True
                        return req.fulfill(body=body, content_type='text/html; charset=utf-8')
                    remaining = self.deadline - monotonic()
                    if (remaining > 0 and asset_count < 10 and request.method == 'GET'
                            and request.resource_type in ('stylesheet', 'script') and same_site(request.url, url)):
                        asset_count += 1
                        try:
                            with self.client.stream('GET', request.url, timeout=min(remaining, 1), follow_redirects=False) as asset:
                                content = _read_body(asset, self.deadline) if asset.is_success else None
                                if content is not None:
                                    return req.fulfill(body=content, content_type=asset.headers.get('content-type', 'text/plain'))
                        except httpx.HTTPError:
                            pass
                    if request.resource_type in ('stylesheet', 'script'):
                        missing_asset = True
                    return req.abort()

                ctx.route('**/*', route)
                page.goto(url, wait_until='load', timeout=1800)
                return None if missing_asset else page.evaluate(_VISIBLE_HTML)
            except (Error, OSError):
                return None


def _read_body(response: httpx.Response, deadline: float) -> bytes | None:
    data = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        data.extend(chunk)
        if len(data) > MAX_BYTES or monotonic() > deadline:
            return None
    return bytes(data)


def _fetch(client: httpx.Client, url: str, site: str, deadline: float, *, xml: bool = False):
    for _ in range(4):
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            with client.stream('GET', url, timeout=min(remaining, 2.0), follow_redirects=False) as response:
                if response.is_redirect:
                    url = _resolve(url, response.headers.get('location', ''))
                    if not url or not same_site(url, site):
                        break
                    continue
                status = response.status_code
                content_type = response.headers.get('content-type', 'text/html').lower()
                if not response.is_success or (not xml and 'html' not in content_type):
                    return url, status, ''
                data = _read_body(response, deadline)
                return url, status, data.decode(response.encoding or 'utf-8', errors='replace') if data else ''
        except (httpx.HTTPError, LookupError):
            break
    return url, None, ''


def _sitemap_candidates(client, site, sitemap, deadline):
    # Useful on JS-heavy homepages where no internal links survived the sample.
    for _ in range(2):
        if not same_site(sitemap, site):
            break
        _, _, body = _fetch(client, sitemap, site, deadline, xml=True)
        try:
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            root = etree.fromstring(body.encode(), parser)
        except etree.XMLSyntaxError:
            break
        urls = [u.strip() for u in root.xpath('./*/*[local-name()="loc"]/text()') if u.strip()]
        if etree.QName(root).localname == 'urlset':
            return urls[:60]
        if etree.QName(root).localname != 'sitemapindex' or not urls:
            break
        sitemap = next((u for u in urls if 'page' in u), urls[0])
    return []


def collect(cfg: Config, db: DB, client: httpx.Client, *, landing_pages=()) -> dict[str, Any]:
    """Collect JSON-ready pages, actions and GET statuses. Unvisited targets have unknown status.

    Scope is a bounded sample. An HTTP control is identified in server HTML; only
    ``rendered`` records have also been observed in a desktop browser viewport.
    A form, button, external handoff or widget is never submitted or pronounced working.
    """
    site = cfg.site.url
    excluded = {norm(u) for u in db.get(f'brand_source_exclusions:{norm(site)}', [])}
    snapshot = dict(site=site, pages=[], actions=[], statuses={}, excluded=sorted(excluded))
    deadline = monotonic() + SECONDS
    queue: dict[str, int] = {}
    seen: set[str] = set()
    statuses = {}
    destinations = {}

    def add(url: str, priority: int):
        url = urldefrag(url).url
        if (not url or not url.startswith(('http://', 'https://')) or not same_site(url, site)
                or norm(url) in excluded or _request_key(url) in seen or ARCHIVE.search(urlsplit(url).path)
                or SKIP.search(urlsplit(url).path)):
            return
        queue[url] = min(priority, queue.get(url, priority))

    add(site, 0)
    for url in landing_pages:
        add(url, 2)
    for url in cfg.site.seed_urls:
        add(_resolve(site, url), 3)
    for row in db.conn.execute("SELECT DISTINCT url FROM page_audits WHERE status='open' ORDER BY url LIMIT 30"):
        add(row[0], 3)
    for row in db.conn.execute("SELECT url FROM pages WHERE kind IN ('home','money','page') ORDER BY CASE kind WHEN 'money' THEN 0 ELSE 1 END,url LIMIT 40"):
        add(row[0], 4)

    sitemap_checked = False
    with ExitStack() as stack:
        renderer = _Renderer(stack, client, deadline)
        while queue and len(seen) < min(MAX_PAGES, max(1, cfg.site.max_pages)) and monotonic() < deadline:
            requested = min(queue, key=queue.get)
            del queue[requested]
            if _request_key(requested) in seen:
                continue
            seen.add(_request_key(requested))
            url, status, body = _fetch(client, requested, site, deadline)
            if status is not None:
                statuses[_request_key(requested)] = status
                snapshot['statuses'][requested] = status
                statuses[_request_key(url)] = status
                destinations[_request_key(requested)] = url
            if norm(url) in excluded or ARCHIVE.search(urlsplit(url).path):
                excluded.update((norm(requested), norm(url)))
                continue
            if not body:
                continue
            seen.add(_request_key(url))
            rendered = None
            if re.search(r'<(?:script|style)\b|rel\s*=\s*["\']?stylesheet', body, re.I):
                rendered = renderer.sample(url, body)
            try:
                page, actions = _scan(rendered or body, url, 'rendered' if rendered else 'http')
            except (ValueError, etree.ParserError):
                continue
            if ARCHIVE.search(page['title']) or ARCHIVE.search(page['heading']):
                excluded.update((norm(requested), norm(url)))
                continue
            snapshot['pages'].append(page)
            for action in actions:
                target = action['target']
                if target and (norm(target) in excluded or ARCHIVE.search(urlsplit(target).path)):
                    continue
                snapshot['actions'].append(action)
                if action['kind'] == 'link' and target and not target.startswith(('mailto:', 'tel:')):
                    priority = 1 if ACTION_WORDS.search(action['label']) else 2
                    add(target, priority)
            if not queue and not sitemap_checked and len(snapshot['pages']) == 1:
                sitemap_checked = True
                sitemap = _resolve(site, cfg.site.sitemap_url or '/sitemap.xml')
                for candidate in _sitemap_candidates(client, site, sitemap, deadline):
                    add(_resolve(site, candidate), 4)

    snapshot['excluded'] = sorted(excluded)
    snapshot['actions'] = [action for action in snapshot['actions']
                           if not action['target'] or norm(action['target']) not in excluded]
    occurrences = defaultdict(set)
    for action in snapshot['actions']:
        if action['region'] in ('header', 'navigation', 'footer'):
            key = (action['kind'], action['region'], action['label'].casefold(), action['target'])
            occurrences[key].add(norm(action['source']))
    for action in snapshot['actions']:
        key = (action['kind'], action['region'], action['label'].casefold(), action['target'])
        action['shared'] = len(occurrences[key]) > 1
        action['destination'] = ''
        if action['kind'] == 'link' and action['target']:
            key = _request_key(action['target'])
            action['status'] = statuses.get(key)
            action['destination'] = destinations.get(key, '')
    return snapshot
