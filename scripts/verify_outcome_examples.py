"""Independent SQLite recount of the frozen outcome examples, using stdlib only."""

import argparse
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit


EXCLUDED_TAGS = {"test", "analytics_test", "qa", "bot", "internal", "synthetic",
                 "opt_out", "opt-out", "opted_out"}


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def micros(value):
    return (timestamp(value) - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def resource(site, url):
    parts = urlsplit(urljoin(site, url))
    return parts.netloc.lower(), parts.path.rstrip("/") or "/"


def tally(raw, releases, start, end, days):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE release (item, revision, host, path, effective INTEGER, ended INTEGER);
        CREATE TABLE event (rownum INTEGER PRIMARY KEY, actor, happened INTEGER, kind, host, path);
    """)
    for item in releases["items"]:
        host, path = resource(releases["site"], item["url"])
        db.execute("INSERT INTO release VALUES (?,?,?,?,?,?)", (
            item["id"], item["revision"], host, path, micros(item["effective_at"]),
            micros(item["end_at"]) if item.get("end_at") else None,
        ))
    excluded_actors = {
        event["actor"] for event in raw["events"] if event.get("actor") and (
            event.get("consent") is False or EXCLUDED_TAGS.intersection(event.get("tags", []))
        )
    }
    seen = {}
    duplicates = []
    excluded = []
    for row, event in enumerate(raw["events"], 1):
        if not event.get("actor") or event["actor"] in excluded_actors:
            excluded.append(row)
            continue
        if event["id"] in seen:
            previous = seen[event["id"]]
            if raw["events"][previous - 1] != event:
                raise ValueError(f"Conflicting versions of source rows {previous} and {row}")
            duplicates.append([previous, row])
            continue
        seen[event["id"]] = row
        if event["name"] in raw["exposure_events"]:
            kind = "view"
        elif event["name"] in raw["outcome_events"]:
            kind = "outcome"
        else:
            continue
        host, path = resource(raw["site"], event.get("url") or "")
        db.execute("INSERT INTO event VALUES (?,?,?,?,?,?)", (
            row, event["actor"], micros(event["at"]), kind, host, path,
        ))
    # Resolve the content revision before joining an outcome. All in-scope
    # follow-up views compete, including those after cohort enrollment closes.
    db.execute("""
        CREATE TEMP VIEW touch AS
        SELECT e.*, r.item, r.revision FROM event e JOIN release r USING (host,path)
        WHERE e.kind='view' AND r.effective = (
            SELECT MAX(s.effective) FROM release s
            WHERE s.host=e.host AND s.path=e.path AND s.effective<=e.happened
        )
        AND (r.ended IS NULL OR e.happened<r.ended)
    """)
    lo, hi = micros(start), micros(end)
    duration = days * 86400000000
    covered = micros(raw["coverage_end"])
    origin = micros(raw["coverage_start"])
    if lo < origin or hi > covered or hi <= lo or days <= 0:
        raise ValueError("These verification examples require full exposure cohort coverage")
    db.execute("""
        CREATE TEMP TABLE enrolled AS SELECT * FROM touch WHERE happened>=? AND happened<?
    """, (lo, hi))
    db.execute("""
        CREATE TEMP TABLE candidate AS
        SELECT o.rownum AS outcome_row, o.actor, o.happened AS outcome_time,
               t.rownum AS touch_row, t.item, t.revision, t.happened AS touch_time
        FROM event o JOIN touch t ON t.actor=o.actor
        WHERE o.kind='outcome' AND t.happened>=? AND t.happened<o.happened
          AND o.happened<=t.happened+? AND o.happened<?
        """, (lo, duration, min(hi + duration, covered)))
    db.execute("""
        CREATE TEMP TABLE latest AS SELECT * FROM candidate c WHERE touch_time=(
            SELECT MAX(touch_time) FROM candidate WHERE outcome_row=c.outcome_row
        )
    """)
    ambiguous = db.execute("""
        SELECT outcome_row FROM (
            SELECT DISTINCT outcome_row,item,revision FROM latest
        ) GROUP BY outcome_row HAVING COUNT(*)>1
    """).fetchall()
    if ambiguous:
        raise ValueError("Concurrent last touches across distinct items or revisions require review")
    db.execute("""
        CREATE TEMP TABLE credited AS
        SELECT * FROM (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY actor ORDER BY outcome_time,outcome_row,touch_row
            ) AS number FROM latest WHERE touch_time<?
        ) WHERE number=1
    """, (hi,))
    evidence = lambda cursor: [dict(r) for r in cursor]
    rows = []
    downstream_observable = raw["complete"] and raw["outcome_events"] and not raw.get("missing_signals")
    for item, revision in db.execute("SELECT item,revision FROM release ORDER BY item,revision"):
        group = item, revision
        exposure_rows = [r[0] for r in db.execute(
            "SELECT rownum FROM enrolled WHERE item=? AND revision=? ORDER BY rownum", group)]
        actors, immature = db.execute("""
            SELECT COUNT(*), COALESCE(SUM(last_view+?>=?),0) FROM (
                SELECT MAX(happened) AS last_view FROM enrolled
                WHERE item=? AND revision=? GROUP BY actor
            )
        """, (duration, covered, *group)).fetchone()
        wins = evidence(db.execute("""
            SELECT touch_row,outcome_row FROM credited WHERE item=? AND revision=? ORDER BY outcome_row
        """, group))
        status = "complete" if downstream_observable and not immature else (
            "missing downstream signal" if not downstream_observable else "incomplete follow-up")
        rows.append(dict(item=item, revision=revision, eligible_actors=actors, observed_later_actors=len(wins),
                         final_later_actors=len(wins) if status == "complete" else None,
                         status=status, incomplete_actor_windows=immature,
                         rate=(len(wins)/actors if actors and status == "complete" else None),
                         exposure_rows=exposure_rows, credited_rows=wins))
    result = dict(
        cohort_start=start, cohort_end_exclusive=end, follow_up_days=days,
        coverage_end_exclusive=raw["coverage_end"], raw_rows=len(raw["events"]),
        duplicate_row_pairs=duplicates, excluded_rows=excluded,
        downstream_rows=[r[0] for r in db.execute("SELECT rownum FROM event WHERE kind='outcome' ORDER BY rownum")],
        all_matching_pairs=evidence(db.execute(
            "SELECT touch_row,outcome_row FROM candidate ORDER BY outcome_row,touch_row")),
        cohort_distinct_actors=db.execute("SELECT COUNT(DISTINCT actor) FROM enrolled").fetchone()[0],
        rows=rows,
    )
    db.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("records", "releases", "output_dir"):
        parser.add_argument(name, type=Path)
    for name in ("start", "end"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--days", required=True, type=int)
    parser.add_argument("--acceptance-variants", action="store_true", help="Include missing-signal and empty-population fixtures")
    args = parser.parse_args()
    raw_bytes = args.records.read_bytes()
    release_bytes = args.releases.read_bytes()
    raw, releases = json.loads(raw_bytes), json.loads(release_bytes)
    if raw["site"] != releases["site"]:
        raise ValueError("Site differs across inputs")
    cases = {"as_recorded": raw}
    if args.acceptance_variants:
        views = [e for e in raw["events"] if e["name"] not in raw["outcome_events"]]
        cases["missing_downstream"] = dict(raw, events=views, missing_signals=raw["outcome_events"])
        cases["source_warning"] = dict(raw, missing_signals=["source coverage cannot be confirmed"])
        cases["observable_no_outcomes"] = dict(raw, events=views)
        cases["verified_empty_population"] = dict(raw, events=[])
    now = datetime.now(timezone.utc)
    details = {
        "frozen_at_utc": now.isoformat(), "records_sha256": digest(raw_bytes),
        "releases_sha256": digest(release_bytes), "checker_sha256": digest(Path(__file__).read_bytes()),
        "source": raw["source"], "site": raw["site"], "releases": releases["items"],
        "evidence_reference": "One-based event array positions in each scenario",
        "cases": {name: tally(data, releases, args.start, args.end, args.days) for name, data in cases.items()},
    }
    target = args.output_dir / f"{urlsplit(raw['site']).hostname}-{now:%Y%m%dT%H%M%S%fZ}.json"
    args.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with target.open("x") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(details, handle, indent=2, allow_nan=False)
        handle.write("\n")
    print(target)


if __name__ == "__main__":
    main()
