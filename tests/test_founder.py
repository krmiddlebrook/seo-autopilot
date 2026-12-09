from autopilot import founder


SITE = "https://studio.test"
HOME, VISIT, BOOK, QUOTE = (SITE + path for path in ("/", "/tours", "/calendar", "/quote"))


def link(source, label, target, status=200, **extra):
    return dict(source=source, label=label, target=target, kind="link", region="content",
                title="", status=status, shared=False, verification="http", **extra)


def snapshot():
    return {"site": SITE, "pages": [{"url": HOME, "title": "Studio"}, {"url": VISIT, "title": "Tours"}],
            "actions": [link(HOME, "Book a tour", VISIT), link(VISIT, "See available times", BOOK, 404),
                        link(HOME, "Request a quote", QUOTE, 410)]}


def test_goal_changes_which_path_to_repair():
    site = snapshot()
    assert founder.suggestions(site)[:2] == ["Book a tour", "Request a quote"]
    tour = founder.recommend(site, "Book more tours", [])
    quote = founder.recommend(site, "Get more qualified quote requests", [])
    assert tour.where == VISIT and BOOK in tour.evidence and "404" in tour.evidence
    assert quote.where == HOME and QUOTE in quote.evidence and "410" in quote.evidence


def test_unknown_goal_gets_a_check_and_network_failure_is_inconclusive():
    site = snapshot()
    item = founder.recommend(site, "License my archival photographs", [])
    assert item.where == HOME and "check" in item.action.lower()
    site["actions"] = [link(HOME, "Book a tour", BOOK, 403)]
    item = founder.recommend(site, "Book more tours", [])
    assert "check" in item.action.lower() and "repair" not in item.action.lower()


def test_support_order_breaks_equal_choices_and_never_beats_primary():
    site = snapshot()
    site["actions"] = [link(HOME, "Book a private tour", BOOK, 404),
                       link(VISIT, "Book a group tour", QUOTE, 404)]
    assert founder.recommend(site, "Book tours", ["Group tours", "Private tours"]).where == VISIT
    assert founder.recommend(site, "Book tours", ["Private tours", "Group tours"]).where == HOME
    site["actions"][0]["status"] = 200
    assert founder.recommend(site, "Book tours", ["Private tours"]).where == VISIT


def test_bare_cli_persists_edits_and_replays_drafts_offline(monkeypatch, tmp_path, capsys):
    import json
    from pathlib import Path

    import httpx
    import pytest

    from autopilot import cli, first_session
    from autopilot.http import make_client

    pages = {"/": '<a href="/tours">Book a tour</a> <a href="/quote">Request a quote</a>',
             "/tours": '<main><a href="/calendar">See available times</a></main>',
             "/quote": '<main><form><label>Email<input required></label><button>Send quote request</button></form></main>'}
    requests = []

    def reply(request):
        requests.append(request)
        assert request.method == "GET"
        if request.url.path in pages:
            return httpx.Response(200, html=pages[request.url.path])
        return httpx.Response(404)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **kw: make_client(httpx.MockTransport(reply)))
    monkeypatch.setattr(cli, "terminal", lambda: True)
    opened = []
    monkeypatch.setattr(first_session.webbrowser, "open", lambda url: opened.append(url) or True)
    replies = iter(["studio.test", "Book more tours", "o", "s", "Qualified inquiries, Sell more prints", ""])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    cli.main([])
    assert opened == [VISIT]
    first = capsys.readouterr().out
    assert founder.QUESTION in first and "HTTP 404" in first
    workspace, = (tmp_path / "output" / "onboarding").iterdir()
    priorities = workspace / "priorities.json"
    assert json.loads(priorities.read_text())["supporting"] == ["Qualified inquiries", "Sell more prints"]
    assert (workspace / "BRIEF.md").is_file()

    monkeypatch.setattr(cli, "terminal", lambda: False)
    attempted = len(requests)
    cli.main(["start", "--show"])
    output = capsys.readouterr().out
    draft = Path(next(line.split(": ", 1)[1] for line in output.splitlines() if line.startswith("Editable first action: ")))
    data = json.loads(draft.read_text())
    data["action"] = "Reconnect the tour calendar link in the booking section."
    draft.write_text(json.dumps(data))
    cli.main(["start", "--show"])
    assert data["action"] in capsys.readouterr().out and len(requests) == attempted
    cli.main(["start", "--show", "--goal", "Request a quote", "--clear-support"])
    second = capsys.readouterr().out
    assert "Send quote request" in second and data["action"] not in second
    assert json.loads(priorities.read_text())["supporting"] == []
    assert json.loads(draft.read_text())["action"] == data["action"]
    with pytest.raises(SystemExit, match="own folder"):
        cli.main(["start", "--url", "another.test"])


def test_bootstrap_and_business_isolation(monkeypatch, tmp_path, capsys):
    import httpx
    from autopilot import cli
    from autopilot.http import make_client

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda **kw: make_client(httpx.MockTransport(lambda r: httpx.Response(404))))
    cli.main(["--config", "one.toml", "start", "--url", "one.test", "--goal", "Sell more paintings"])
    capsys.readouterr()
    cli.main(["--config", "two.toml", "start", "--url", "two.test"])
    result = capsys.readouterr().out
    assert founder.QUESTION in result and "Sell more paintings" not in result
    assert "--config two.toml start --show --goal" in result
    cli.main(["--config", "one.toml", "start", "--show"])
    assert "Sell more paintings" in capsys.readouterr().out


def test_first_run_uses_authorized_landing_without_interactive_signin(cfg, monkeypatch, capsys):
    import json
    import httpx
    from autopilot import cli, search_console
    from autopilot.http import make_client

    source = cfg.root / "autopilot.toml"
    source.write_text(source.read_text().replace("gsc_enabled = false", "gsc_enabled = true"))
    visited = []
    def respond(request):
        if request.url.host == "www.googleapis.com":
            assert json.loads(request.content)["dimensions"] == ["page"]
            return httpx.Response(200, json={"rows": [{"keys": ["https://example.com/offers"], "clicks": 8}]})
        visited.append(str(request.url))
        if request.url.path == "/offers":
            return httpx.Response(200, html='<main><a href="/calendar">Reserve a seat</a></main>')
        return httpx.Response(404)

    def token(config, *, interactive):
        assert not interactive
        return "authorized-test-token"

    monkeypatch.chdir(cfg.root)
    monkeypatch.setattr(cli, "make_client", lambda **kw: make_client(httpx.MockTransport(respond)))
    monkeypatch.setattr(search_console, "gsc_token", token)
    cli.main(["start", "--goal", "Book seats"])
    result = capsys.readouterr().out
    assert "https://example.com/offers" in visited
    assert "HTTP 404" in result and "8 clicks" in result


def test_migrate_saved_priorities_once_and_preserve_manual_changes(cfg, db):
    import json
    from autopilot.health import norm
    from autopilot.onboarding_files import SiteFiles
    earlier = {"primary": "Book lessons", "supporting": ["Sell kits", "Get inquiries"]}
    db.set("founder_priorities:" + norm(cfg.site.url), earlier)
    files = SiteFiles(cfg, db)
    assert files.priorities() == earlier
    edited = {"primary": "Get inquiries", "supporting": ["Book lessons"]}
    files.priority_file.write_text(json.dumps(edited))
    assert SiteFiles(cfg, db).priorities() == edited


def test_broken_path_for_different_offer_does_not_override_selected_goal():
    site = snapshot()
    site["actions"] = [link(HOME, "Book a business retreat", BOOK, 404),
                       link(VISIT, "Book a garden consultation", QUOTE, 200)]
    choice = founder.recommend(site, "Book more garden consultations", ["Business retreats"])
    assert choice.where == VISIT and "business retreat" not in choice.action
