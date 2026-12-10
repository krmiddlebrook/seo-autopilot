"""Read a bounded, site-scoped PostHog event export for item attribution."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from .config import Config, secret
from .indexing import _lit


def _utc(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Event coverage needs timestamp strings")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Event coverage needs timezone-aware timestamps")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _query(cfg, client, sql, columns):
    m = cfg.measure
    response = client.post(
        f"{m.posthog_host.rstrip('/')}/api/projects/{m.posthog_project_id}/query/",
        headers={"Authorization": f"Bearer {secret(m.posthog_api_key_env)}"},
        json={"query": {"kind": "HogQLQuery", "query": sql}, "name": "seo-autopilot item outcome records"},
        timeout=60,
    )
    response.raise_for_status()
    raw = response.json()
    if not isinstance(raw, dict) or raw.get("error") or raw.get("columns") != columns or not isinstance(raw.get("results"), list):
        raise ValueError("PostHog did not return the expected event query columns")
    if raw.get("hasMore"):
        raise ValueError("PostHog reported more records. Request a shorter window")
    return raw["results"]


def fetch_posthog_events(cfg: Config, client: httpx.Client, *, paths: list[str], start: str, end: str,
                         environment: str = "production") -> dict:
    """Query exact article pageviews and all configured site outcome events in [start, end).

    The event UUID is hashed at the source for repeatable evidence lookups. Only a
    site-scoped hash of the actor leaves PostHog. Never export form fields or URLs
    from an outcome. A window count detects truncation even under an API row cap.
    """
    m = cfg.measure
    if not (m.posthog_project_id and m.posthog_events):
        raise ValueError("Configure measure.posthog_project_id and measure.posthog_events first")
    start, end = _utc(start), _utc(end)
    if start >= end or end > _utc(datetime.now(timezone.utc).isoformat()):
        raise ValueError("Supply an increasing coverage interval ending by now")
    if any(datetime.fromisoformat(t).microsecond for t in (start, end)):
        raise ValueError("PostHog coverage bounds must be whole seconds")
    sql_start, sql_end = (t[:19].replace("T", " ") for t in (start, end))
    site = cfg.site.url.rstrip("/")
    parsed_site = urlsplit(site)
    host = parsed_site.hostname or ""
    origin = parsed_site._replace(path="", query="", fragment="").geturl()
    host = host.removeprefix("www.")
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError("Expected a site hostname")
    if not paths or any(not re.fullmatch(r"/[A-Za-z0-9._~/%-]*", p) or p.startswith("//") for p in paths):
        raise ValueError("Supply at least one site-relative article path without a query or fragment")
    path_variants = set(paths)
    for path in paths:
        if path != "/":
            path_variants.update((path.rstrip("/"), path.rstrip("/") + "/"))
    path_set = ", ".join(f"'{p}'" for p in sorted(path_variants))
    outcomes = ", ".join(_lit(name) for name in m.posthog_events)
    if "$pageview" in m.posthog_events:
        raise ValueError("An exposure event cannot also be an outcome")
    qa_flag = "lower(coalesce(toString(properties.analytics_test), ''))"
    scope = (f"lower(toString(properties.$host)) IN ({_lit(host)}, {_lit('www.' + host)}) "
             f"AND properties.environment = {_lit(environment)}")
    if m.posthog_site:
        scope += f" AND properties.site = {_lit(m.posthog_site)}"
    path_expr = "toString(properties.$pathname)"
    # A full page load can reset the native QA property. A marker on any page
    # in this site's observed interval excludes that browser's other records.
    qa_actors = f"""SELECT distinct_id FROM events WHERE {scope}
        AND timestamp >= toDateTime('{sql_start}', 'UTC') AND timestamp < toDateTime('{sql_end}', 'UTC')
        AND {qa_flag} IN ('true', '1') AND notEmpty(distinct_id) GROUP BY distinct_id"""
    prefix = f"seo-autopilot/{m.posthog_project_id}/{host}"
    actor_prefix, event_prefix = _lit(prefix + "/actor/"), _lit(prefix + "/event/")
    query = f"""SELECT
        lower(SHA256(concat({event_prefix}, toString(uuid)))) AS event_key,
        if(empty(distinct_id), '', lower(SHA256(concat({actor_prefix}, distinct_id)))) AS actor_key,
        timestamp, event,
        if(event = '$pageview', {path_expr}, '') AS article_path,
        multiIf({qa_flag} IN ('true', '1') OR distinct_id IN ({qa_actors}), 1,
                {qa_flag} IN ('false', '0'), 0, -1) AS is_qa,
        count() OVER () AS matched
      FROM events
      WHERE timestamp >= toDateTime('{sql_start}', 'UTC')
        AND timestamp < toDateTime('{sql_end}', 'UTC')
        AND {scope}
        AND ((event = '$pageview' AND {path_expr} IN ({path_set})) OR event IN ({outcomes}))
      ORDER BY timestamp, uuid LIMIT 10000"""
    cols = ["event_key", "actor_key", "timestamp", "event", "article_path", "is_qa", "matched"]
    rows = _query(cfg, client, query, cols)
    events = []
    for event_key, actor_key, stamp, name, path, qa, total in rows:
        if not isinstance(event_key, str) or not re.fullmatch(r"[0-9a-f]{64}", event_key):
            raise ValueError("PostHog did not return pseudonymous identifiers")
        if actor_key not in ("", None) and (not isinstance(actor_key, str) or not re.fullmatch(r"[0-9a-f]{64}", actor_key)):
            raise ValueError("PostHog did not return pseudonymous identifiers")
        if (name == "$pageview" and path not in path_variants) or (name != "$pageview" and name not in m.posthog_events):
            raise ValueError("PostHog returned an event outside the requested scope")
        if total != len(rows):
            raise ValueError("PostHog event export was truncated. Request a shorter window")
        if qa not in (-1, 0, 1):
            raise ValueError("PostHog did not return a recognized QA state")
        event = {"id": event_key, "at": _utc(stamp), "actor": actor_key or None, "name": name}
        if name == "$pageview":
            event["url"] = origin + (path.rstrip("/") or "/")
        if qa == 1:
            event["tags"] = ["analytics_test"]
        elif qa == -1:
            event["tags"] = ["qa_status_unknown"]
        events.append(event)
    # A successful empty query does not show that the tracker delivers this signal.
    # For absent names, verify delivery independently on any page of the same site.
    absent = {"$pageview", *m.posthog_events} - {e["name"] for e in events}
    missing = []
    control = {}
    if absent:
        names = ", ".join(_lit(name) for name in sorted(absent))
        since = (datetime.fromisoformat(end) - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        sql = f"""SELECT event, count() AS n FROM events WHERE {scope} AND {qa_flag} IN ('true', '1', 'false', '0')
            AND timestamp >= toDateTime('{since}', 'UTC') AND timestamp < toDateTime('{sql_end}', 'UTC')
            AND event IN ({names}) GROUP BY event ORDER BY event LIMIT 1000"""
        counts = dict(_query(cfg, client, sql, ["event", "n"]))
        if any(name not in absent or type(count) is not int or count < 0 for name, count in counts.items()):
            raise ValueError("PostHog returned invalid delivery counts")
        control = {"start": since.replace(" ", "T") + "Z", "end": end, "site_event_counts": counts}
        missing = [f"No same-site {environment} delivery evidence for {name}"
                   for name in sorted(absent) if not counts.get(name)]
    if any("qa_status_unknown" in e.get("tags", []) for e in events):
        missing.append("Some records lack an explicit production QA flag")
    return {
        "site": site, "source": f"PostHog project {m.posthog_project_id}", "coverage_start": start,
        "coverage_end": end, "complete": not missing, "exposure_events": ["$pageview"],
        "outcome_events": list(m.posthog_events), "events": events,
        "excluded_tags": ["qa_status_unknown"],
        "scope": {"paths": sorted(set(paths)), "site_property": m.posthog_site, "host": host,
                  "environment": environment}, "missing_signals": missing, "signal_control": control,
        "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
    }
