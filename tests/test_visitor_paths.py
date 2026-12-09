"""Site snapshots use only the visitor paths the sampler actually observed."""

import httpx

from autopilot import visitor_paths
from autopilot.health import norm


SITE = 'https://example.com'


def test_collect_observes_paths_and_preserves_unknowns(cfg, db):
    nav = '<nav><a href="/reserve">Book a tour</a><a href="/services">Our services</a></nav>'
    pages = {
        '/': nav + '''<main><h1>Room to grow</h1><a href="/services">Services</a>
                <a href="/retired-service">Book an old package</a><a href="/archive/fall">Join fall classes</a>
                <a hidden href="/unlisted">Get an estimate</a></main>''',
        '/services': nav + '''<main><h1>Private events</h1><a href="/consult">Request a quote</a>
                <iframe title="Reserve tickets" src="https://tickets.test/shop"></iframe></main>''',
        '/consult': '''<main><h1>Get a private event quote</h1><form method="post" action="/submit" aria-label="Request an estimate">
                <label>Name<input required></label><button disabled>Send request</button></form></main>''',
        '/scheduled': '<h1>Consultation</h1><a href="mailto:hello@example.com">Email the studio</a>',
    }
    db.set(f'brand_source_exclusions:{norm(SITE)}', [SITE + '/retired-service/'])
    db.upsert_page(dict(url=SITE + '/scheduled', kind='money'))
    calls = []

    def replay(req):
        calls.append((req.method, req.url.path))
        assert req.url.host == 'example.com'
        return httpx.Response(200, headers={'content-type': 'text/html'}, text=pages[req.url.path]) if req.url.path in pages else httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(replay)) as client:
        snap = visitor_paths.collect(cfg, db, client)
    assert {p['url'].rstrip('/') for p in snap['pages']} == {SITE + p.rstrip('/') for p in pages}
    books = [a for a in snap['actions'] if a['label'] == 'Book a tour']
    assert len(books) == 2 and all(a['shared'] and a['region'] == 'navigation' and a['status'] == 404 for a in books)
    actions = {a['label']: a for a in snap['actions']}
    assert actions['Request a quote']['status'] == 200
    form = actions['Request an estimate']
    assert form['required_fields'] == 1 and form['status'] is None and form['target'] == SITE + '/submit'
    assert 'disabled' in form['problem'] and 'Name' in form['context']
    assert actions['Reserve tickets']['status'] is None and actions['Reserve tickets']['kind'] == 'widget'
    assert actions['Email the studio']['target'] == 'mailto:hello@example.com'
    assert set(calls) == {('GET', path) for path in [*pages, '/reserve']}
    assert set(actions).isdisjoint({'Book an old package', 'Join fall classes', 'Get an estimate'})


def test_redirects_and_unavailable_targets(cfg, db):
    def respond(req):
        if req.url.path == '/':
            return httpx.Response(200, headers={'content-type': 'text/html'}, text='<a href="/space/">Reserve a space</a><a href="/store/">Shop passes</a>')
        if req.url.path == '/space/':
            return httpx.Response(302, headers={'location': '/new-space/'})
        if req.url.path == '/new-space/':
            return httpx.Response(200, headers={'content-type': 'text/html'}, text='<h1>Reserve</h1>')
        raise httpx.ConnectTimeout('offline')

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = visitor_paths.collect(cfg, db, client)
    by_label = {a['label']: a for a in result['actions']}
    assert by_label['Reserve a space']['status'] == 200
    assert by_label['Reserve a space']['destination'] == SITE + '/new-space/'
    assert by_label['Shop passes']['status'] is None
    assert any(p['url'].endswith('/new-space/') for p in result['pages'])


def test_rendered_controls_drive_inspection(cfg, db, monkeypatch):
    body = '<script>/* hydrates */</script><a href="/old">Order archived plan</a>'
    rendered = '<main><h1>Service calls</h1><a href="/new">Book a service call</a></main>'
    monkeypatch.setattr(visitor_paths._Renderer, 'sample', lambda self, url, source: rendered)
    calls = []

    def respond(req):
        calls.append(req.url.path)
        return httpx.Response(200, headers={'content-type': 'text/html'}, text=body) if req.url.path == '/' else httpx.Response(410)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        snap = visitor_paths.collect(cfg, db, client)
    assert calls == ['/', '/new']
    assert snap['actions'][0]['verification'] == 'rendered'
    assert snap['actions'][0]['status'] == 410


def test_sparse_home_discovers_service_from_sitemap(cfg, db):
    def respond(req):
        if req.url.path == '/sitemap.xml':
            return httpx.Response(200, headers={'content-type': 'application/xml'},
                                  text='<urlset><url><loc>https://example.com/services</loc></url></urlset>')
        body = '<h1>Welcome</h1>' if req.url.path == '/' else '<a href="tel:123">Call for an estimate</a>'
        return httpx.Response(200, headers={'content-type': 'text/html'}, text=body)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        snap = visitor_paths.collect(cfg, db, client)
    assert {page['url'] for page in snap['pages']} == {SITE, SITE + '/services'}
    assert [a['label'] for a in snap['actions']] == ['Call for an estimate']


def test_compare_forms_by_labels_fieldsets_choices_and_submit_route(cfg, db):
    pages = {
        '/': '<nav><a href="/new-client">New client</a><a href="/get-in-touch">Get in touch</a></nav>',
        '/new-client': '''<h1>Meet a coach</h1><form id="intake" action="/intake" method="post">
            <fieldset><legend>Contact information</legend><label for="email">Your email</label>
            <input id="email" type="email" required></fieldset>
            <fieldset><legend>Your session</legend><label>Session type<select required>
               <option value="">Please choose</option><option>Intro lesson</option><option>Group clinic</option>
               <optgroup disabled><option>Cancelled class</option></optgroup></select></label></fieldset>
            <input type="hidden" name="old-id" required></form>
            <button form="intake" formaction="/reserve">Reserve my session</button>''',
        '/get-in-touch': '''<h1>Ask our team</h1><h2 id="team-form">Membership help</h2>
            <form aria-labelledby="team-form" action="/contact"><label>Message<textarea required></textarea></label>
            <input type="submit" value="Send my question"></form>
            <form aria-label="Newsletter"><label>Subscribe by email<input type="email" aria-required="true"></label>
            <button>Join the mailing list</button></form>''',
    }

    def replay(req):
        assert req.method == 'GET'
        return httpx.Response(200, headers={'content-type': 'text/html'}, text=pages[req.url.path])

    with httpx.Client(transport=httpx.MockTransport(replay)) as client:
        snapshot = visitor_paths.collect(cfg, db, client)
    forms = [a for a in snapshot['actions'] if a['kind'] == 'form']
    assert len(forms) == 3
    booking = next(form for form in forms if form['source'].endswith('/new-client'))
    assert booking['label'] == booking['submit_label'] == 'Reserve my session'
    assert booking['accessible_name'] == '' and booking['method'] == 'post'
    assert booking['submit_controls'] == [dict(label='Reserve my session', target=SITE + '/reserve',
                                               method='post', disabled=False)]
    assert booking['fields'] == [
        dict(label='Your email', type='email', required=True, disabled=False, legend='Contact information', options=[]),
        dict(label='Session type', type='select', required=True, disabled=False, legend='Your session',
             options=['Intro lesson', 'Group clinic']),
    ]
    alternate = [form for form in forms if form['source'].endswith('/get-in-touch')]
    assert [(form['form_index'], form['accessible_name'], form['submit_label']) for form in alternate] == [
        (1, 'Membership help', 'Send my question'), (2, 'Newsletter', 'Join the mailing list')]
    assert alternate[0]['fields'][0]['label'] == 'Message' and alternate[1]['fields'][0]['required']
