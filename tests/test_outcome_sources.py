import json

import httpx
import pytest

from autopilot.outcome_sources import fetch_posthog_events


COLS = ["event_key", "actor_key", "timestamp", "event", "article_path", "is_qa", "matched"]
BOUNDS = {"paths": ["/blog/example"], "start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}


@pytest.fixture
def project(cfg, monkeypatch):
    cfg.measure.posthog_project_id = "123"
    cfg.measure.posthog_site = "example"
    cfg.measure.posthog_events = ["inquiry_accepted"]
    monkeypatch.setenv(cfg.measure.posthog_api_key_env, "test-read-key")
    return cfg


def test_production_snapshot_preserves_precision_and_native_qa(project):
    def respond(request):
        assert request.url.path == "/api/projects/123/query/"
        assert request.headers["Authorization"] == "Bearer test-read-key"
        q = json.loads(request.content)["query"]["query"]
        for predicate in ("properties.environment = 'production'", "properties.site = 'example'",
                          "properties.$host", "count() OVER ()", "properties.analytics_test",
                          "'/blog/example', '/blog/example/'", "SHA256("):
            assert predicate in q
        qa_browser_scope = q.split("distinct_id IN (SELECT distinct_id FROM events WHERE ", 1)[1].split("GROUP BY distinct_id", 1)[0]
        assert "properties.site = 'example'" in qa_browser_scope and "properties.environment" in qa_browser_scope
        assert "properties.analytics_test" in qa_browser_scope and "timestamp <" in qa_browser_scope
        assert "$pathname" not in qa_browser_scope and "event IN" not in qa_browser_scope
        return httpx.Response(200, json={"columns": COLS, "results": [
            ["a" * 64, "b" * 64, "2026-01-01T12:00:00.005001Z", "$pageview", "/blog/example/", 1, 2],
            ["c" * 64, "b" * 64, "2026-01-01T12:05:00.123456Z", "inquiry_accepted", "", 0, 2],
        ]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = fetch_posthog_events(project, client, **BOUNDS)
    assert result["complete"] and result["missing_signals"] == []
    view, outcome = result["events"]
    assert view["tags"] == ["analytics_test"]
    assert view["at"] == "2026-01-01T12:00:00.005001Z"
    assert view["url"] == "https://example.com/blog/example" and "url" not in outcome
    assert result["scope"]["paths"] == ["/blog/example"]


@pytest.mark.parametrize("counts,complete", [([["$pageview", 500], ["inquiry_accepted", 2]], True),
                                           ([["$pageview", 500]], False), ([], False)])
def test_empty_export_needs_independent_observation_for_each_signal(project, counts, complete):
    calls = []
    def respond(request):
        q = json.loads(request.content)["query"]["query"]
        calls.append(q)
        if len(calls) == 1:
            return httpx.Response(200, json={"columns": COLS, "results": []})
        assert "GROUP BY event" in q and "properties.environment = 'production'" in q
        assert "properties.site = 'example'" in q and "properties.$host" in q
        return httpx.Response(200, json={"columns": ["event", "n"], "results": counts})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = fetch_posthog_events(project, client, **BOUNDS)
    assert len(calls) == 2 and result["complete"] is complete
    assert result["signal_control"]["site_event_counts"] == dict(counts)
    assert bool(result["missing_signals"]) != complete and result["events"] == []


@pytest.mark.parametrize("change,message", [
    ({"actor_key": "someone@example.invalid"}, "pseudonymous"),
    ({"matched": 2}, "truncated"),
    ({"article_path": "/other"}, "outside"),
])
def test_source_cannot_promote_unsafe_or_incomplete_rows(project, change, message):
    event = dict(zip(COLS, ["a" * 64, "b" * 64, "2026-01-01T12:00:00Z", "$pageview", "/blog/example", 0, 1]))
    event.update(change)
    payload = {"columns": COLS, "results": [[event[c] for c in COLS]]}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))) as client:
        with pytest.raises(ValueError, match=message):
            fetch_posthog_events(project, client, **BOUNDS)


def test_unset_test_flag_cannot_enter_eligible_cohort(project):
    payload = {"columns": COLS, "results": [
        ["a" * 64, "b" * 64, "2026-01-01T12:00:00Z", "$pageview", "/blog/example", -1, 2],
        ["c" * 64, "d" * 64, "2026-01-01T12:05:00Z", "inquiry_accepted", "", 0, 2],
    ]}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))) as client:
        result = fetch_posthog_events(project, client, **BOUNDS)
    assert result["complete"] is False and result["missing_signals"]
    assert result["events"][0]["tags"] == result["excluded_tags"] == ["qa_status_unknown"]
