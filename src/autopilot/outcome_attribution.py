"""Revision-specific associations between observed exposures and subsequent business events."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import groupby
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

EXCLUDED_TAGS = {"test", "qa", "bot", "internal", "synthetic", "analytics_test"}
TRACKING_QUERY = {"gclid", "fbclid", "msclkid", "dclid", "gbraid", "wbraid"}


def _instant(value, label):
    try:
        instant = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(instant, datetime) or instant.utcoffset() is None:
            raise ValueError
        return instant.astimezone(UTC)
    except (ValueError, TypeError):
        raise ValueError(f"{label} must be a timestamp with a UTC offset") from None


def _iso(value):
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def _label(value):
    return isinstance(value, str) and value.strip() and value.isprintable()


def _labels(values, label):
    if not isinstance(values, list) or not all(_label(v) for v in values):
        raise ValueError(f"{label} must be a list of nonempty strings")
    return set(values)


def _page(site, url):
    """Identify a same-site route, retaining non-campaign query parameters."""
    if not _label(url) or not url.startswith(("/", "https://", "http://")):
        return None
    root = urlsplit(site)
    try:
        parts = urlsplit(urljoin(site, url))
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password
                or parts.hostname.removeprefix("www.") != root.hostname.removeprefix("www.")
                or parts.port != root.port):
            return None
    except ValueError:
        return None
    path = parts.path.rstrip("/") or "/"
    prefix = root.path.rstrip("/")
    if prefix and path != prefix and not path.startswith(prefix + "/"):
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY])
    return path + ("?" + query if query else "")


@dataclass(eq=False)
class _Edition:
    item: dict
    path: str
    start: datetime | None
    end: datetime | None
    submitted: datetime | None
    actors: set = field(default_factory=set)
    page_ids: set = field(default_factory=set)
    exposure_ids: set = field(default_factory=set)
    latest_exposure: datetime | None = None
    evidence: list = field(default_factory=list)
    issues: set = field(default_factory=set)

    def valid_at(self, at):
        earliest = self.start or self.submitted
        return (earliest is None or at >= earliest) and (self.end is None or at < self.end)

    def verified(self):
        return self.start is not None and _label(self.item.get("revision"))


def _inventory(items, site):
    editions, routes = [], defaultdict(list)
    keys = set()
    for item in items:
        if not isinstance(item, dict) or not _label(item.get("id")):
            raise ValueError("An inventory item needs a stable id")
        path = _page(site, item.get("url"))
        if path is None:
            raise ValueError("Inventory URL must belong to the snapshot site")
        start = _instant(item["effective_at"], "effective_at") if item.get("effective_at") else None
        end = _instant(item["end_at"], "end_at") if item.get("end_at") else None
        key = (item["id"], item.get("revision"), start)
        if key in keys or (start and end and start >= end):
            raise ValueError("Duplicate edition or invalid release interval")
        keys.add(key)
        receipt = item.get("submitted_at") or item.get("proof", {}).get("submitted")
        submitted = _instant(receipt, "submitted_at") if receipt else None
        edition = _Edition(item, path, start, end, submitted)
        routes[path].append(edition)
        editions.append(edition)
    for versions in routes.values():
        starts = sorted({v.start for v in versions if v.start})
        following = dict(zip(starts, starts[1:]))
        for v in versions:
            boundary = following.get(v.start)
            if boundary and (v.end is None or v.end > boundary):
                v.end = boundary
    return editions, routes


@dataclass(frozen=True)
class _Event:
    key: str
    at: datetime
    actor: str
    name: str
    path: str | None
    business_id: str | None


class _Diagnostics:
    def __init__(self):
        self.counts = Counter()
        self.ids = defaultdict(list)
        self.issues = set()

    def record(self, reason, key=None, issue=None):
        self.counts[reason] += 1
        if key:
            self.ids[reason].append(key)
        if issue:
            self.issues.add(issue)


def _excluded_actors(rows, tags, site):
    blocked = set()
    for row in rows:
        if not isinstance(row, dict) or (row.get("url") and not _page(site, row["url"])):
            continue
        actor = row.get("actor")
        if _label(actor) and (row.get("consent", True) is not True or tags & _labels(row.get("tags", []), "tags")):
            blocked.add(actor)
    return blocked


def _read_events(snapshot, routes, views, outcomes, start, until, diag):
    rows = snapshot.get("events")
    if rows is None:
        diag.issues.add("Event export unavailable")
        return []
    if not isinstance(rows, list):
        raise ValueError("events must be a list")
    tags = EXCLUDED_TAGS | _labels(snapshot.get("excluded_tags", []), "excluded_tags")
    blocked = _excluded_actors(rows, tags, snapshot["site"])
    groups = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each event must be an object")
        name = row.get("name")
        if name not in views | outcomes:
            continue
        actor, key = row.get("actor"), row.get("id")
        if (row.get("consent", True) is not True or actor in blocked
                or tags & _labels(row.get("tags", []), "tags")):
            diag.record("excluded_traffic")
            continue
        try:
            at = _instant(row.get("at"), "event timestamp")
        except ValueError:
            diag.record("missing_timestamp", key, "An event lacks a usable timestamp")
            continue
        if not start <= at < until:
            continue
        url = row.get("url")
        path = _page(snapshot["site"], url)
        if url and path is None:
            diag.record("off_site")
            continue
        if name in views and path is None:
            diag.record("missing_page", key, "An exposure lacks a page identity")
            continue
        if name in views and path not in routes:
            continue
        if not _label(key):
            diag.record("missing_event_id", issue="An event lacks a stable source reference")
            continue
        if not _label(actor):
            diag.record("missing_actor", key, "An event lacks the shared visitor identity")
            continue
        business_id = row.get("outcome_id")
        if business_id is not None and not _label(business_id):
            raise ValueError("outcome_id must be a nonempty source identifier")
        groups[key].append(_Event(key, at, actor, name, path, business_id))
    events = []
    for key, batch in groups.items():
        if len(set(batch)) > 1:
            diag.record("conflicting_event", key, "Conflicting records share a source event ID")
            continue
        for _ in batch[1:]:
            diag.record("duplicate_event", key)
        events.append(batch[0])
    events.sort(key=lambda e: (e.at, e.key))
    owners = defaultdict(set)
    for e in events:
        if e.business_id and e.name in outcomes:
            owners[e.business_id].add(e.actor)
    seen, accepted = set(), []
    for e in events:
        if e.business_id and e.name in outcomes:
            if len(owners[e.business_id]) != 1:
                diag.record("conflicting_outcome", e.key, "One business outcome has different visitor identities")
                continue
            if e.business_id in seen:
                diag.record("duplicate_outcome", e.key)
                continue
            seen.add(e.business_id)
        accepted.append(e)
    return accepted


@dataclass
class _Touch:
    at: datetime
    candidates: dict[_Edition, _Event]
    uncertain: bool


def _latest_touch(at, same_time, previous):
    # A gap can conceal the content served. Keep earlier candidates until a
    # verified exposure replaces them, so the uncertainty reaches affected items.
    gap = any(not versions or any(not v.verified() for v in versions) for _, versions in same_time)
    candidates = previous.candidates.copy() if gap and previous else {}
    for event, versions in reversed(same_time):
        candidates.update((v, event) for v in versions)
    return _Touch(at, candidates, gap or len(candidates) != 1)


def _credit(outcome, latest, credited, uncertain_actors, window, cohort_end, diag):
    if outcome.actor in credited:
        diag.record("repeat_outcome", outcome.key)
        return
    if not latest:
        diag.record("no_prior_exposure", outcome.key)
        return
    if outcome.at - latest.at > window:
        diag.record("outside_window", outcome.key)
        return
    candidates = {v: e for v, e in latest.candidates.items()
                  if e.at < cohort_end and outcome.at - e.at <= window}
    if not candidates:
        diag.record("ambiguous_credit" if latest.uncertain else "followup_touch_won", outcome.key)
        return
    if latest.uncertain or outcome.actor in uncertain_actors:
        for v in candidates:
            v.issues.add("An outcome could not be assigned to one verified revision")
        diag.record("ambiguous_credit", outcome.key)
        uncertain_actors.add(outcome.actor)
        return
    version, exposure = next(iter(candidates.items()))
    version.evidence.append(dict(exposure_id=exposure.key, outcome_id=outcome.key,
                                 exposed_at=_iso(exposure.at), outcome_at=_iso(outcome.at)))
    credited.add(outcome.actor)


def _match(events, routes, views, window, end, diag):
    latest, credited, uncertain_actors = {}, set(), set()
    for at, simultaneous in groupby(events, key=lambda e: e.at):
        incoming = defaultdict(list)
        for event in simultaneous:
            if event.name not in views:
                # Only a strictly earlier timestamp establishes order.
                _credit(event, latest.get(event.actor), credited, uncertain_actors, window, end, diag)
                continue
            versions = [v for v in routes[event.path] if v.valid_at(at)]
            incoming[event.actor].append((event, versions))
            if not versions:
                diag.record("outside_release", event.key)
                if at < end:
                    # Receipt checks bound our knowledge, while a declared retirement
                    # is a real cutoff. A later pageview can still be the old content.
                    for v in routes[event.path]:
                        if v.item.get("bounds_from_checks") and (v.submitted is None or at >= v.submitted):
                            v.issues.add("Page traffic fell outside the verified public checks")
                            v.page_ids.add(event.key)
                continue
            if at >= end:
                continue
            for v in versions:
                v.page_ids.add(event.key)
            if len(versions) != 1 or not versions[0].verified():
                for v in versions:
                    v.issues.add("A page exposure lacks a unique verified revision")
                continue
            v = versions[0]
            v.latest_exposure = at
            v.actors.add(event.actor)
            v.exposure_ids.add(event.key)
        for actor, same_time in incoming.items():
            latest[actor] = _latest_touch(at, same_time, latest.get(actor))


def _report(v, start, end, window, source_start, source_end, issues):
    row = {k: v.item.get(k) for k in ("id", "url", "revision")}
    reasons = v.issues | issues
    if not v.verified():
        reasons.add("Release time or revision unavailable")
    first = max(start, v.start or v.submitted or start)
    last = min(end, v.end or end)
    if first >= last:
        reasons.add("Release was outside the exposure cohort")
    exposure_covered = source_start is not None and source_end is not None and source_start <= first and source_end >= last
    status = "unknown" if reasons else "complete"
    if not exposure_covered and source_start is not None and source_end is not None:
        reasons.add("Exposure coverage does not span the release cohort")
        if status == "complete":
            status = "incomplete"
    # After enrollment is observed in full, only real encounters have open windows.
    deadline = v.latest_exposure + window if v.latest_exposure else None
    if source_end is not None and deadline is not None and source_end <= deadline:
        reasons.add(f"Outcome follow-up includes {_iso(deadline)}")
        if status == "complete":
            status = "incomplete"
    exposed, converted = len(v.actors), len(v.evidence)
    decision = {
        "unknown": "Recover the missing evidence before judging this revision.",
        "incomplete": "Collect the remaining observation window and rerun.",
        "complete": ("Review distribution before evaluating the offer." if not exposed else
                     "Repeat the approach as a test and compare the next cohort." if converted else
                     "Hold expansion. Check the route to the business action and measure another cohort.")
    }[status]
    if "proof" in v.item:
        row["proof"] = v.item["proof"]
    return dict(**row, effective_at=_iso(v.start), end_at=_iso(v.end), submitted_at=_iso(v.submitted),
                cohort_start=_iso(first) if first < last and v.verified() else None,
                cohort_end=_iso(last) if first < last and v.verified() else None, status=status,
                exposed=exposed if exposure_covered and status != "unknown" else None,
                converted=converted if status == "complete" else None,
                rate=converted / exposed if exposed and status == "complete" else None,
                observed_exposed=exposed, observed_converted=converted, evidence=v.evidence,
                exposure_ids=sorted(v.exposure_ids), page_exposure_ids=sorted(v.page_ids),
                reasons=sorted(reasons), decision=decision)


def attribute_outcomes(items, snapshot, *, start, end, window_days=7):
    """Attribute one tracked visitor once across a release cohort and its follow-up.

    Coverage and exposure intervals are UTC [start, end). The elapsed outcome window
    is (exposure, exposure + window]. Inputs must use the same site-scoped actor ID.
    A complete source attests both signals are available for eligible tracked traffic.
    An outcome may omit its page on a site-scoped server export.
    """
    start, end = _instant(start, "start"), _instant(end, "end")
    if start >= end or type(window_days) is not int or not 1 <= window_days:
        raise ValueError("Use an increasing cohort interval and a positive whole number of follow-up days")
    site = snapshot["site"]
    if not _label(site) or not urlsplit(site).hostname or urlsplit(site).scheme not in {"http", "https"}:
        raise ValueError("site must be an absolute HTTP(S) URL")
    window = timedelta(days=window_days)
    views = _labels(snapshot.get("exposure_events", []), "exposure_events")
    outcomes = _labels(snapshot.get("outcome_events", []), "outcome_events")
    if views & outcomes or outcomes & {"$pageview", "$autocapture", "$screen"}:
        raise ValueError("A qualifying business outcome must be distinct from tracking an exposure")
    source_start, source_end = (_instant(snapshot[k], k) if snapshot.get(k) else None
                                for k in ("coverage_start", "coverage_end"))
    if source_start and source_end and source_start >= source_end:
        raise ValueError("Coverage must be an increasing interval")
    diag = _Diagnostics()
    diag.issues.update(_labels(snapshot.get("missing_signals", []), "missing_signals"))
    if source_start is None or source_end is None:
        diag.issues.add("Source coverage boundaries unavailable")
    if snapshot.get("complete") is not True:
        diag.issues.add("Source completeness unverified")
    if not views or not outcomes:
        diag.issues.add("Exposure or business outcome signal unavailable")
    if not _label(snapshot.get("source")):
        diag.issues.add("Source provenance unavailable")
    editions, routes = _inventory(items, site)
    if "paths" in snapshot.get("scope", {}):
        scoped = {_page(site, path) for path in _labels(snapshot["scope"]["paths"], "scope.paths")}
        if set(routes) - scoped:
            diag.issues.add("Source omits an inventory page; competing release encounters are unobserved")
    events = _read_events(snapshot, routes, views, outcomes, max(start, source_start or start),
                          min(end + window, source_end or end + window), diag)
    _match(events, routes, views, window, end, diag)
    return dict(site=site, source=snapshot.get("source"), start=_iso(start), end=_iso(end), window_days=window_days,
                coverage_start=_iso(source_start), coverage_end=_iso(source_end),
                exposure_events=sorted(views), outcome_events=sorted(outcomes),
                items=[_report(v, start, end, window, source_start, source_end, diag.issues) for v in editions],
                diagnostics=dict(diag.counts), diagnostic_ids={k: sorted(ids) for k, ids in diag.ids.items()})
