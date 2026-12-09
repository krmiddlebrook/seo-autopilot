import json
import re
import shlex
import sys

import httpx
import pytest

from autopilot import cli
from autopilot.llm import FakeLLM
from conftest import SITE, page_html

SPRING = "/clinics/spring"
WINTER = "/clinics/winter"
SPRING_OFFER = "Spring footwork intensive"
WINTER_OFFER = "Winter lantern workshop"


@pytest.fixture
def clinics(cfg, monkeypatch):
    pages = {
        "/": page_html("Clinic directory", f'<h1>Clinics</h1><a href="{SPRING}">Available classes</a>'),
        SPRING: page_html("Spring clinic", f"<h1>{SPRING_OFFER}</h1><p>Train with us this spring.</p>"),
        WINTER: page_html("Winter clinic", f"<h1>{WINTER_OFFER}</h1><p>Archived program from last year.</p>"),
    }
    queries = []

    def respond(req):
        if req.url.host == "suggestqueries.google.com":
            query = req.url.params["q"]
            queries.append(query)
            return httpx.Response(200, json=[query, [f"{query} equipment checklist for beginners"]])
        site = f"https://{req.url.host}"
        path = req.url.path
        if path == "/sitemap.xml":
            locs = "".join(f"<url><loc>{site}{url}</loc></url>" for url in pages)
            return httpx.Response(200, text=f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>')
        if path == "/robots.txt":
            return httpx.Response(200, text=f"Sitemap: {site}/sitemap.xml")
        if path in pages:
            return httpx.Response(200, html=pages[path])
        return httpx.Response(404)

    def model_response(system, prompt, json_mode):
        names = [name for name in (SPRING_OFFER, WINTER_OFFER) if name in prompt]
        return json.dumps({"offerings": [{"name": name} for name in names], "themes": names})

    model = FakeLLM(model_response)
    monkeypatch.chdir(cfg.root)
    monkeypatch.setattr(cli, "make_llm", lambda *args: model)
    monkeypatch.setattr(cli, "make_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(respond)))
    return model, pages, queries


def source_urls(prompt):
    return re.findall(r"^### (\S+) \(", prompt, re.M)


def review(monkeypatch, capsys, *choices):
    # Drive the review by the URLs the owner sees, independent of sorting and numbering.
    steps = iter(choices)
    previews = []

    def answer(prompt):
        output = capsys.readouterr().out
        rows = re.findall(r"^(\d+)\. \[(use|excluded)\] (\S+)$", output, re.M)
        previews.append([url for _, status, url in rows if status == "use"])
        choice = next(steps)
        if choice in ("done", "cancel"):
            return choice
        return next(number for number, _, url in rows if url == choice)

    monkeypatch.setattr("builtins.input", answer)
    return previews


def test_unattended_baseline(clinics):
    model, _, queries = clinics
    cli.main(["onboard"])
    assert set(source_urls(model.calls[0][1])) == {SITE + "/", SITE + SPRING, SITE + WINTER}
    assert set(queries) == {SPRING_OFFER, WINTER_OFFER}


def test_review_recrawl_recommendation_and_health(clinics, monkeypatch, capsys):
    model, pages, queries = clinics
    previews = review(monkeypatch, capsys, SITE + WINTER, "done")
    cli.main(["onboard", "--review"])
    assert set(previews[0]) == {SITE + "/", SITE + SPRING, SITE + WINTER}
    assert previews[-1] == [SITE + "/", SITE + SPRING] == source_urls(model.calls[0][1])
    for run in range(2):
        if run:
            # A sitemap spelling change is still the excluded resource.
            pages[WINTER + "/"] = pages.pop(WINTER)
            cli.main(["onboard", "--recrawl"])
        assert len(model.calls) == run + 1
        prompt = model.calls[-1][1]
        assert source_urls(prompt) == [SITE + "/", SITE + SPRING]
        assert SPRING_OFFER in prompt and WINTER_OFFER not in prompt
        assert queries == [SPRING_OFFER] * (run + 1)
        capsys.readouterr()
        cli.main(["brand"])
        assert json.loads(capsys.readouterr().out)["offerings"] == [{"name": SPRING_OFFER}]
        cli.main(["topics", "list"])
        topics = capsys.readouterr().out.lower()
        assert f"{SPRING_OFFER.lower()} equipment checklist for beginners" in topics and "winter" not in topics
        with pytest.raises(SystemExit):
            cli.main(["health", "--json"])
        issues = json.loads(capsys.readouterr().out)["issues"]
        assert any(i["check"] == "orphan" and i["url"].rstrip("/") == SITE + WINTER for i in issues)


def test_empty_review_preserves_brand_and_can_restore(clinics, monkeypatch, capsys, tmp_path):
    model, _, queries = clinics
    saved = {"business_name": "Owner edited", "themes": ["manually edited"]}
    edited = tmp_path / "edited.json"
    edited.write_text(json.dumps(saved))
    cli.main(["brand", "--edit", str(edited)])
    review(monkeypatch, capsys, SITE + WINTER, SITE + "/", SITE + SPRING, "done")
    for args in (["--review"], []):
        with pytest.raises(SystemExit, match=r"onboard --review"):
            cli.main(["onboard", *args])
    assert not model.calls and not queries
    capsys.readouterr()
    cli.main(["brand"])
    assert json.loads(capsys.readouterr().out) == saved
    review(monkeypatch, capsys, SITE + SPRING, "done")
    cli.main(["onboard", "--review"])
    assert source_urls(model.calls[0][1]) == [SITE + SPRING]


def test_replacements_cancel_and_site_isolation(clinics, monkeypatch, capsys, tmp_path):
    model, pages, _ = clinics
    for name in ("a", "b", "c"):
        pages[f"/clinics/{name}"] = f"<html><body><main><p>Join short course {name} for beginners.</p></main></body></html>"
    previews = review(monkeypatch, capsys, SITE + WINTER, "done")
    cli.main(["onboard", "--review"])
    assert SITE + "/clinics/c" not in previews[0]
    assert SITE + "/clinics/c" in previews[-1]
    assert previews[-1] == source_urls(model.calls[0][1])
    review(monkeypatch, capsys, SITE + WINTER, "cancel")
    with pytest.raises(SystemExit, match="cancel"):
        cli.main(["onboard", "--review"])
    cli.main(["onboard"])
    assert source_urls(model.calls[-1][1]) == previews[-1]
    second = tmp_path / "second"
    second.mkdir()
    monkeypatch.chdir(second)
    cli.main(["init", "--url", "https://second.test"])
    cli.main(["onboard"])
    assert "https://second.test" + WINTER in source_urls(model.calls[-1][1])


def test_agent_reviews_across_commands_without_terminal(clinics, monkeypatch, capsys):
    model, _, queries = clinics
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("agent flow opened a prompt"))

    def preview(*args):
        cli.main(["onboard", "--preview", "--json", *args])
        return json.loads(capsys.readouterr().out)

    with monkeypatch.context() as offline:
        offline.setattr(cli, "make_llm", lambda *_: pytest.fail("preview opened a model"))
        original = preview()
        winter = next(p for p in original["sources"] if p["url"] == SITE + WINTER)
        assert winter["title"] == "Winter clinic" and WINTER_OFFER in winter["excerpt"]
        choice = preview("--exclude", SITE + WINTER)
        assert [p["url"] for p in choice["sources"]] == [SITE + "/", SITE + SPRING]
        assert choice["excluded"] == [winter]
        assert preview("--exclude", SITE + WINTER) == choice
        with pytest.raises(SystemExit, match="preview"):
            cli.main(["onboard", "--approve", original["review_id"]])
        with pytest.raises(SystemExit):
            preview("--exclude", SITE + SPRING, "--exclude", SITE + "/typo")
        assert preview() == choice
    assert not queries
    cli.main(["onboard", "--approve", choice["review_id"]])
    assert source_urls(model.calls[-1][1]) == [SITE + "/", SITE + SPRING]
    assert queries == [SPRING_OFFER]
    capsys.readouterr()
    assert preview("--restore", SITE + WINTER) == original


def test_agent_rechecks_changed_content_and_recovers_empty_preview(clinics, capsys):
    model, pages, queries = clinics
    cli.main(["onboard", "--preview", "--json"])
    first = json.loads(capsys.readouterr().out)
    pages[SPRING] = page_html("New spring offering", "<h1>Spring balance camp</h1>")
    cli.main(["crawl"])
    with pytest.raises(SystemExit, match="preview"):
        cli.main(["onboard", "--approve", first["review_id"]])
    capsys.readouterr()
    cli.main(["onboard", "--preview", "--json", "--exclude", SITE + "/", "--exclude", SITE + SPRING,
              "--exclude", SITE + WINTER])
    empty = json.loads(capsys.readouterr().out)
    assert empty["sources"] == [] and "--restore" in empty["next_step"]
    with pytest.raises(SystemExit, match="restore"):
        cli.main(["onboard", "--approve", empty["review_id"]])
    assert not model.calls and not queries


def test_explicit_brand_review_invites_owner_and_displays_page_titles(clinics, monkeypatch, capsys):
    cli.main(["init", "--url", SITE, "--force"])
    assert "onboard --preview" in capsys.readouterr().out
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def approve(prompt):
        output = capsys.readouterr().out
        assert "Do these pages still describe what you offer?" in output
        assert "Winter clinic" in output and SITE + WINTER in output
        return "done"

    monkeypatch.setattr("builtins.input", approve)
    cli.main(["onboard", "--review"])
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("unattended onboarding opened a prompt"))
    cli.main(["onboard", "--unattended"])


def test_copyable_approval_keeps_config_and_model_mode(clinics, capsys, tmp_path):
    config = tmp_path / "clinic settings.toml"
    (tmp_path / "autopilot.toml").rename(config)
    cli.main(["--config", str(config), "--fake", "onboard", "--preview", "--json"])
    preview = json.loads(capsys.readouterr().out)
    command = re.search(r"`([^`]+)`", preview["next_step"])[1]
    argv = shlex.split(command)
    assert preview["approve_argv"] == argv
    assert argv == ["autopilot", "--config", str(config), "--fake", "onboard", "--approve", preview["review_id"]]
    cli.main(argv[1:])
