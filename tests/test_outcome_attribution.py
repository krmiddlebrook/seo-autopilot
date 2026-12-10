from copy import deepcopy

import pytest

from autopilot.outcome_attribution import attribute_outcomes


SITE = "https://club.example"
FIRST = {"id": "article:4", "url": SITE + "/guide", "revision": "release-a",
         "effective_at": "2026-11-01T00:00:00Z"}
START, END = "2026-11-02T00:00:00Z", "2026-11-04T00:00:00Z"


def event(key, hour, name="$pageview", url="/guide", actor="visitor", **kwargs):
    return dict(id=key, at=f"2026-11-{hour}:00Z", actor=actor, name=name, url=url, **kwargs)


def snapshot(events, **kwargs):
    data = dict(site=SITE, source="site event export", coverage_start=START,
                coverage_end="2026-11-12T00:00:00Z", complete=True,
                exposure_events=["$pageview"], outcome_events=["booking_confirmed"], events=events)
    return {**data, **kwargs}


def run(events, items=None, **kwargs):
    return attribute_outcomes(items or [FIRST], snapshot(events, **kwargs), start=START, end=END)


def test_strict_order_retries_delayed_and_distinct_actors():
    view = event("v1", "02T00:00", url="https://www.club.example/guide/?utm_source=google#book")
    observed = [event("old", "02T00:00", "booking_confirmed", None), view, view,
                event("again", "02T00:01"), event("b", "08T00:00", "booking_confirmed", None, outcome_id="order-1"),
                event("retry", "08T03:00", "booking_confirmed", None, outcome_id="order-1"),
                event("next", "08T04:00", "booking_confirmed", None),
                event("miss", "02T06:00", actor="other"),
                event("late", "09T06:01", "booking_confirmed", None, actor="other")]
    result = run(observed)
    assert result == run(list(reversed(observed)))
    row = result["items"][0]
    assert (row["status"], row["exposed"], row["converted"], row["rate"]) == ("complete", 2, 1, 0.5)
    assert row["evidence"][0]["exposure_id"] == "again" and row["evidence"][0]["outcome_id"] == "b"
    assert row["evidence"][0]["outcome_at"] == "2026-11-08T00:00:00Z"
    assert result["diagnostics"]["duplicate_event"] == 1
    assert result["diagnostics"]["duplicate_outcome"] == 1


def test_last_eligible_touch_across_revisions_items_and_followup():
    second = {**FIRST, "revision": "release-b", "effective_at": "2026-11-03T03:00:00Z"}
    other = {**FIRST, "id": "refresh:8", "url": SITE + "/plans"}
    events = [
        event("a", "02T02:00"), event("at-release", "03T03:00"),
        event("conversion", "03T03:05", "booking_confirmed", None), event("p", "03T03:06", url="/plans"),
        event("repeat", "03T03:09", "booking_confirmed", None),
        event("before", "02T02:00", actor="other"), event("return", "04T00:00", url="/plans", actor="other"),
        event("out", "04T02:00", "booking_confirmed", None, actor="other"),
        event("first", "02T01:00", actor="prior"), event("after-change", "03T05:00", "booking_confirmed", None, actor="prior"),
    ]
    rows = run(events, [FIRST, second, other])["items"]
    assert [(r["exposed"], r["converted"]) for r in rows] == [(3, 1), (1, 1), (1, 0)]
    assert rows[0]["end_at"] == second["effective_at"]
    assert rows[0]["evidence"][0]["outcome_id"] == "after-change"


def test_ambiguous_touches_and_missing_version_do_not_receive_credit():
    other = {**FIRST, "id": "refresh:8", "url": SITE + "/plans"}
    rows = run([event("v", "02T02:00"), event("w", "02T02:00", url="/plans"),
                event("o", "02T02:01", "booking_confirmed", None)], [FIRST, other])["items"]
    assert all(r["status"] == "unknown" and r["converted"] is None for r in rows)
    assert all(r["observed_exposed"] == 1 and not r["evidence"] for r in rows)
    row = run([event("v", "02T02:00")], [{**FIRST, "revision": None}])["items"][0]
    assert (row["status"], row["exposed"], row["page_exposure_ids"], row["exposure_ids"]) == ("unknown", None, ["v"], [])


def test_known_zero_without_denominator_vs_incomplete_and_unknown():
    assert (zero := run([])["items"][0])["exposed"] == zero["converted"] == 0
    assert zero["rate"] is None and zero["status"] == "complete"
    view = event("v", "03T23:00")
    row = run([view], coverage_end=END)["items"][0]
    assert (row["status"], row["exposed"], row["converted"], row["rate"]) == ("incomplete", 1, None, None)
    for changes in (dict(complete=False), dict(missing_signals=["Booking collector unavailable"]),
                    dict(coverage_start=None)):
        row = run([view], **changes)["items"][0]
        assert row["status"] == "unknown" and row["converted"] is None and row["observed_exposed"] == 1
    row = run([view, event("broken", "03T23:10", "booking_confirmed", None, actor=None)])["items"][0]
    assert row["status"] == "unknown" and row["converted"] is None
    assert "broken" in run([view, event("broken", "03T23:10", actor=None)])["diagnostic_ids"]["missing_actor"]


def test_exclude_consent_qa_foreign_sites_and_unrelated_routes():
    events = [event("qa-view", "02T01:00", actor="tester"),
              event("qa-flag", "03T05:00", "test_marker", None, actor="tester", tags=["qa"]),
              event("no-consent", "03T00:00", actor="private", consent=False),
              event("external", "03T04:00", url="https://other.example/guide"),
              event("sibling", "03T04:00", url="/guide-2"),
              event("query", "03T04:00", url="/guide?product=different"),
              event("valid", "03T00:00"), event("x", "03T04:00", "booking_confirmed", "https://other.example/done")]
    result = run(events)
    row = result["items"][0]
    assert (row["exposed"], row["converted"], row["exposure_ids"]) == (1, 0, ["valid"])
    assert "private" not in str(result) and "no-consent" not in str(result)


def test_conflicting_event_ids_and_outcome_window_edge():
    view = event("v", "02T00:00")
    row = run([view, event("inside", "09T00:00", "booking_confirmed", None)])["items"][0]
    assert row["converted"] == 1
    row = run([view, {**view, "actor": "different"}])["items"][0]
    assert row["status"] == "unknown" and not row["exposure_ids"]
    row = run([view, event("after-watermark", "09T00:00", "booking_confirmed", None)],
              coverage_end="2026-11-09T00:00:00Z")["items"][0]
    assert row["observed_converted"] == 0 and row["converted"] is None


def test_impossible_policy_refused_and_inputs_not_mutated():
    items = [deepcopy(FIRST)]
    events = [event("v", "02T01:00")]
    original = deepcopy(events)
    run(events, items)
    assert events == original and items == [FIRST]
    with pytest.raises(ValueError):
        run(events, outcome_events=["$pageview"])
    with pytest.raises(ValueError):
        attribute_outcomes(items, snapshot(events), start="2026-11-01", end=END)


def test_unverified_followup_touch_blocks_earlier_credit_and_keeps_event_references():
    plans = {**FIRST, "id": "refresh:8", "url": SITE + "/plans", "end_at": "2026-11-03T00:00:00Z"}
    events = [event("guide-view", "02T01:00"), event("unverified-return", "04T00:00", url="/plans"),
              event("booking", "04T02:00", "booking_confirmed", None)]
    result = run(events, [FIRST, plans])
    guide, changed = result["items"]
    assert guide["status"] == "unknown" and guide["observed_converted"] == 0
    assert result["diagnostic_ids"]["outside_release"] == ["unverified-return"]
    assert result["diagnostic_ids"]["ambiguous_credit"] == ["booking"]
    assert (changed["cohort_start"], changed["cohort_end"]) == (START, "2026-11-03T00:00:00Z")


def test_future_pending_revision_cannot_obscure_earlier_confirmed_exposure():
    pending = {**FIRST, "id": "refresh:9", "revision": "release-b", "effective_at": None,
               "proof": {"submitted": "2026-11-07T00:00:00Z"}}
    result = run([event("v", "02T01:00"), event("b", "02T01:01", "booking_confirmed", None)], [FIRST, pending])
    old, new = result["items"]
    assert old["status"] == "complete" and old["converted"] == 1
    assert new["status"] == "unknown" and new["page_exposure_ids"] == []
    assert new["cohort_start"] is None and new["cohort_end"] is None


def test_export_for_one_page_cannot_report_another_page_as_measured_zero():
    second = {**FIRST, "id": "another", "url": SITE + "/another"}
    result = run([], [FIRST, second], scope={"paths": ["/guide"]})
    assert result["items"][1]["converted"] is None
    assert result["items"][1]["status"] == "unknown"


def test_gap_between_public_checks_cannot_turn_known_page_traffic_into_a_version_zero():
    item = {**FIRST, "effective_at": START, "end_at": "2026-11-02T00:01:00Z",
            "bounds_from_checks": True, "proof": {"submitted": START}}
    row = run([event("unverified-view", "03T01:00")], [item])["items"][0]
    assert row["status"] == "unknown" and row["converted"] is None
    assert row["page_exposure_ids"] == ["unverified-view"]
