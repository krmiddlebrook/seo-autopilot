import json
from pathlib import Path

from autopilot.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "outcomes"


def test_owner_can_open_report_and_reconcile_to_source_without_site_credentials(tmp_path, capsys):
    path = tmp_path / "decision"
    main(["outcomes", "report", "--releases", str(FIXTURE / "releases.json"),
          "--snapshot", str(FIXTURE / "records.json"), "--start", "2026-11-10T00:00:00Z",
          "--end", "2026-11-12T00:00:00Z", "--window-days", "7", "--save", str(path)])
    text = (path / "report.md").read_text()
    assert text.startswith("**Executive summary.**")
    assert all(name in text for name in ["events.json", "releases.json", "article:1", "inquiry", "s2", "s7"])
    assert json.loads((path / "events.json").read_text()) == json.loads((FIXTURE / "records.json").read_text())
    assert "report.md" in capsys.readouterr().out


def test_next_item_uses_normal_approval_and_the_same_measurement_source(cfg, db, tmp_path, monkeypatch):
    """A third approved article reaches the report without a new event, tag, or manifest entry."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import httpx
    from autopilot import cli
    from autopilot.http import make_client
    from autopilot.publish.markdown import split_frontmatter
    from autopilot.render import to_html

    cfg.publish.target = "markdown"
    cfg.publish.status = "publish"
    cfg.publish.markdown.dir = str(tmp_path / "blog")
    cfg.indexnow.enabled = False
    cfg.measure.posthog_project_id = "100"
    cfg.measure.posthog_events = ["contact_form_submitted"]
    monkeypatch.setenv(cfg.measure.posthog_api_key_env, "fixture-key")
    epoch = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=9)
    now = epoch
    import autopilot.outcome_releases as releases

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(releases, "datetime", Clock)
    def service(request):
        if request.url.host == "example.com":
            slug = request.url.path.rstrip("/").split("/")[-1]
            path = tmp_path / "blog" / (slug + "." + cfg.publish.markdown.format)
            if not path.exists():
                return httpx.Response(404)
            _, markdown = split_frontmatter(path.read_text())
            return httpx.Response(200, text=f"<main><h1>{slug}</h1>{to_html(markdown)}</main>")
        sql = json.loads(request.content)["query"]["query"]
        assert all("/blog/" + slug in sql for slug in ["first", "second", "third"])
        columns = ["event_key", "actor_key", "timestamp", "event", "article_path", "is_qa", "matched"]
        t = epoch + timedelta(hours=1)
        return httpx.Response(200, json={"columns": columns, "results": [
            ["a"*64, "f"*64, t.isoformat(), "$pageview", "/blog/third", 0, 2],
            ["b"*64, "f"*64, (t+timedelta(hours=1)).isoformat(), "contact_form_submitted", "", 0, 2],
        ]})
    # A new Ctx per CLI invocation, with the same persisted site database.
    from autopilot.db import DB
    monkeypatch.setattr(cli, "Ctx", lambda _: SimpleNamespace(cfg=cfg, db=DB(db.path),
                         client=make_client(transport=httpx.MockTransport(service))))
    for slug in ["first", "second", "third"]:
        item = db.insert_article({"uid": slug, "slug": slug, "h1": slug, "keyword": slug,
               "status": "pending_review", "meta_title": slug, "meta_description": "Program guide",
               "markdown": "Program for " + slug, "html": to_html("Program for " + slug)})
        main(["articles", "approve", str(item)])
    now += timedelta(days=8)
    main(["outcomes", "report", "--start", epoch.isoformat(), "--end", (epoch+timedelta(days=1)).isoformat(),
          "--window-days", "7", "--save", str(tmp_path / "proof")])
    report = json.loads((tmp_path / "proof/report.json").read_text())
    assert [(r["exposed"], r["converted"]) for r in report["items"]] == [(0, 0), (0, 0), (1, 1)]


def test_acceptance_replays_match_independent_sql_counts_and_event_pairs():
    import runpy
    from autopilot.outcome_attribution import attribute_outcomes

    reference = runpy.run_path(str(FIXTURE.parents[2] / "scripts" / "verify_outcome_examples.py"))["tally"]
    start, end = "2026-11-10T00:00:00Z", "2026-11-12T00:00:00Z"
    for prefix in ["", "mixed-actor-"]:
        releases = json.loads((FIXTURE / (prefix + "releases.json")).read_text())
        raw = json.loads((FIXTURE / (prefix + "records.json")).read_text())
        views = [e for e in raw["events"] if e["name"] not in raw["outcome_events"]]
        for case in [raw, {**raw, "events": views, "missing_signals": ["inquiry"]},
                     {**raw, "events": views}, {**raw, "events": []}]:
            expected = reference(case, releases, start, end, 7)
            actual = attribute_outcomes(releases["items"], case, start=start, end=end)
            rows = {(row["id"], row["revision"]): row for row in actual["items"]}
            for count in expected["rows"]:
                row = rows[(count["item"], count["revision"])]
                assert (row["observed_exposed"], row["converted"], row["rate"]) == (
                    count["eligible_actors"], count["final_later_actors"], count["rate"])
                assert set(row["exposure_ids"]) == {case["events"][i-1]["id"] for i in count["exposure_rows"]}
                pairs = {(case["events"][p["touch_row"]-1]["id"], case["events"][p["outcome_row"]-1]["id"])
                         for p in count["credited_rows"]}
                assert {(p["exposure_id"], p["outcome_id"]) for p in row["evidence"]} == pairs
