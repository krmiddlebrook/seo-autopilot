import httpx

from autopilot import pipeline
from autopilot.outcome_releases import inventory, verify_releases
from autopilot.http import make_client
from autopilot.render import to_html


def publish(cfg, db, client, slug, status="publish"):
    item = db.insert_article({
        "slug": slug, "uid": slug, "status": "approved", "h1": "Guide " + slug,
        "meta_title": "Guide " + slug, "meta_description": "A guide",
        "keyword": slug, "markdown": "Choose the [program](/program) for " + slug + ".",
        "html": to_html("Choose the [program](/program) for " + slug + "."),
    })
    pipeline.publish_article(cfg, db, client, item, status=status, log=lambda *_: None)
    return item


def test_normal_release_discovers_next_item_and_verifies_the_served_revision(cfg, db, tmp_path):
    cfg.publish.target = "markdown"
    cfg.publish.markdown.dir = str(tmp_path / "blog")
    cfg.indexnow.enabled = False
    public_pages = {}
    def serve(request):
        page = public_pages.get(str(request.url))
        return httpx.Response(200 if page else 404, text=page or "")
    with make_client(transport=httpx.MockTransport(serve)) as client:
        ids = [publish(cfg, db, client, slug) for slug in ["first", "second", "third"]]
        publish(cfg, db, client, "unfinished", status="draft")
        initial = inventory(db, cfg.site.url)
        assert {row["id"] for row in initial} == {f"article:{i}" for i in ids}
        assert all(row["effective_at"] is None for row in initial)
        article = db.article(ids[-1])
        url = article["remote_url"]
        public_pages[url] = f'<main><h1>{article["h1"]}</h1>{article["html"]}</main>'
        verify_releases(cfg, db, client)
        third = next(row for row in inventory(db, cfg.site.url) if row["url"] == url)
        assert third["effective_at"] and third["end_at"] and third["revision"]
        assert third["proof"]["last_match"] >= third["effective_at"]
        pipeline.publish_article(cfg, db, client, ids[-1], status="publish", log=lambda *_: None)
        assert len(inventory(db, cfg.site.url)) == 3
        public_pages[url] = public_pages[url].replace('href="/program"', 'href="/expired"')
        verify_releases(cfg, db, client)
        changed = next(row for row in inventory(db, cfg.site.url) if row["url"] == url)
        assert changed["proof"]["state"] == "changed"
        assert changed["end_at"] <= changed["proof"]["checked_at"]


def test_older_database_release_is_discovered_but_never_backdated(cfg, db, client):
    db.insert_article({"uid":"old", "h1":"Earlier article", "slug":"earlier", "status":"published",
        "publish_status":"publish", "published_at":"2024-11-02T01:00:00Z",
        "remote_url":cfg.site.url + "/earlier", "html":"<p>Historic copy</p>"})
    verify_releases(cfg, db, client)
    [release] = inventory(db, cfg.site.url)
    assert release["effective_at"] is None
    assert release["proof"]["state"] == "unverified"


def test_later_content_refresh_can_append_to_the_previous_version(cfg, db, tmp_path):
    from autopilot.outcome_releases import record

    url = cfg.site.url + "/guide"
    old = "<p>Pick a program.</p>"
    updated = old + "<p>Request the Monday trial.</p>"
    with db.transaction():
        record(db, cfg.site.url, "article", {"id": 1, "html": old, "h1": "Guide"}, url, "2026-11-01T00:00:00Z")
        record(db, cfg.site.url, "refresh", {"id": 2, "new_body": updated, "body_format": "html"},
               url, "2026-11-02T00:00:00Z")
    with make_client(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, text=f"<main><h1>Guide</h1>{updated}</main>"))) as client:
        verify_releases(cfg, db, client, only_url=url)
    previous, current = inventory(db, cfg.site.url)
    assert not previous["effective_at"]
    assert current["effective_at"]
