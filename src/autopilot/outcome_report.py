"""Render and replay the owner's version-specific outcome report."""

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .health import norm
from .outcome_attribution import attribute_outcomes
from .outcome_releases import inventory, verify_releases


def _load(path):
    with Path(path).open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return data


def _time(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("Specify a timestamp with its UTC offset.")
    return result.astimezone(timezone.utc)


def _quantity(count, noun):
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def render(report, releases):
    rows = report["items"]
    first = next((r for r in rows if r["id"] == releases.get("focus")), rows[0] if rows else None)
    summary = "No released items were found for this site."
    if first:
        summary = (f"The focus release has {_quantity(first['observed_exposed'], 'observed browser')} and "
                   f"{_quantity(first['observed_converted'], 'linked outcome')} to date. {first['decision']}")
    lines = [f"**Executive summary.** This report helps decide whether to repeat a release. It joins each "
             f"observed page revision to a later action using one browser ID. {summary} "
             "It assumes stable browser IDs and served content between release checks. Consent choices and "
             "device changes limit coverage. Incremental impact remains unknown.", "",
             "# Release outcomes", ""]
    if releases.get("decision_question"):
        lines.extend([releases["decision_question"], ""])
    lines.extend([f"Exposure cohort from **{report['start']}** to **{report['end']}**, end exclusive.",
                  f"Each eligible encounter can receive credit for up to **{_quantity(report['window_days'], 'day')}**.",
                  f"Source coverage from {report['coverage_start'] or 'unknown'} to {report['coverage_end'] or 'unknown'}, end exclusive.",
                  f"Exposure signal `{', '.join(report['exposure_events'])}`. Valuable action `{', '.join(report['outcome_events'])}`.",
                  ""])
    if releases.get("timing"):
        lines += [releases["timing"], ""]
    lines += ["| Release | Cohort status | Exposed browsers | Browsers reaching outcome | Rate |",
              "| --- | --- | ---: | ---: | ---: |"]
    for row in rows:
        rate = f"{row['rate']:.1%}" if row["rate"] is not None else "Unavailable"
        exposed = row["exposed"] if row["exposed"] is not None else "Unknown"
        converted = row["converted"] if row["converted"] is not None else "Pending" if row["status"] == "incomplete" else "Unknown"
        lines.append(f"| [{row['id']}]({row['url']}) | {row['status']} | {exposed} | {converted} | {rate} |")
    lines += ["", "The last eligible release encounter receives credit. Each observed browser can count once "
              "per revision for exposure and once across this cohort for an outcome. A later visit during "
              "follow-up can take credit away from a cohort encounter. Browser counts can overlap across rows.", ""]
    for row in rows:
        reasons = " ".join(row["reasons"])
        item = next(r for r in releases["items"] if r["id"] == row["id"])
        heading = item.get("title", row["id"])
        lines += [f"## {heading}", "", f"**Decision.** {row['decision']}", "",
                  f"The records contain {_quantity(row['observed_exposed'], 'browser')}, {row['observed_converted']} with a subsequent outcome. {reasons}".rstrip(),
                  "", f"Revision `{row['revision'] or 'unverified'}`, effective {row['effective_at'] or 'unknown'}, "
                  f"end exclusive {row['end_at'] or 'open or unknown'}.", ""]
        if row.get("cohort_start"):
            lines.extend([f"This revision was eligible from {row['cohort_start']} to {row['cohort_end']}.", ""])
        if item.get("proof", {}).get("source_file"):
            lines.extend([f"[Open the served article]({row['url']}) · [Inspect this revision]({item['proof']['source_file']})", ""])
        if row["evidence"]:
            lines += ["| Exposure record | Event time (UTC) | Outcome record | Event time (UTC) |",
                      "| --- | --- | --- | --- |"]
            for pair in row["evidence"]:
                lines.append(f"| `{pair['exposure_id']}` | {pair['exposed_at']} | `{pair['outcome_id']}` | {pair['outcome_at']} |")
            lines.append("")
    lines += [f"**Evidence.** {report['source'] or 'Source unavailable'}. Each ID in the count detail "
              "identifies a row in the local export. Inspect source coverage, exclusions and the served revision "
              "before using the numbers. [Event records](events.json) · [Release evidence](releases.json) · "
              "[Count detail and exclusions](report.json)", ""]
    return "\n".join(lines)


def _bundle(path, releases, snapshot, report, markdown):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise ValueError(f"Report directory already exists: {path}. Choose a new directory for this observation.")
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        directory = Path(tmp) / "report"
        directory.mkdir(mode=0o700)
        for name, data in [("releases", releases), ("events", snapshot), ("report", report)]:
            (directory / f"{name}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        (directory / "report.md").write_text(markdown, encoding="utf-8")
        directory.rename(path)


def _live_snapshot(ctx, releases, start, end, days):
    from .outcome_sources import fetch_posthog_events
    until = min(_time(end) + timedelta(days=days), datetime.now(timezone.utc).replace(microsecond=0))
    if _time(start) >= until:
        raise ValueError("The requested exposure cohort has not started.")
    paths = sorted({urlsplit(r["url"]).path or "/" for r in releases["items"]})
    if not paths:
        raise ValueError("No releases found. Check this site's published items.")
    try:
        return fetch_posthog_events(ctx.cfg, ctx.client, paths=paths, start=start, end=until.isoformat())
    except (httpx.HTTPError, RuntimeError, ValueError) as error:
        return dict(site=ctx.cfg.site.url, source="PostHog", exposure_events=["$pageview"],
                    outcome_events=ctx.cfg.measure.posthog_events, events=[], complete=False,
                    missing_signals=[str(error) if isinstance(error, ValueError) else
                                     f"Could not read the configured PostHog project ({type(error).__name__})"])


def command(args):
    from .cli import Ctx
    ctx = None
    try:
        if args.action == "releases" or not (args.releases and args.snapshot):
            ctx = Ctx(args)
        if getattr(args, "releases", None):
            releases = _load(args.releases)
        else:
            verify_releases(ctx.cfg, ctx.db, ctx.client)
            releases = {"site": ctx.cfg.site.url, "items": inventory(ctx.db, ctx.cfg.site.url)}
        if not isinstance(releases.get("site"), str) or not isinstance(releases.get("items"), list):
            raise ValueError("Release input needs a site URL and an items list.")
        if ctx and norm(releases["site"]) != norm(ctx.cfg.site.url):
            raise ValueError("Release inventory belongs to a different configured site.")
        if args.action == "releases":
            print(json.dumps(releases, indent=2))
            return
        if not 1 <= args.window_days <= 365 or _time(args.start) >= _time(args.end):
            raise ValueError("Use an increasing UTC cohort and a follow-up period of 1 to 365 days.")
        snapshot = (_load(args.snapshot) if args.snapshot else
                    _live_snapshot(ctx, releases, args.start, args.end, args.window_days))
        if not isinstance(snapshot.get("site"), str) or norm(releases["site"]) != norm(snapshot["site"]):
            raise ValueError("Release inventory and event export must belong to the same site.")
        report = attribute_outcomes(releases["items"], snapshot, start=args.start, end=args.end, window_days=args.window_days)
        markdown = render(report, releases)
        destination = args.save
        if not destination and not args.snapshot and not args.json:
            destination = ctx.cfg.output_dir / "outcomes" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        if destination:
            path = Path(destination)
            _bundle(path, releases, snapshot, report, markdown)
            print(f"Saved {path / 'report.md'}")
        else:
            print(json.dumps(report, indent=2) if args.json else markdown)
    finally:
        if ctx:
            ctx.client.close()
            ctx.db.close()


def add_parser(sub):
    outcomes = sub.add_parser("outcomes", help="trace a served release to later business actions")
    outcomes.set_defaults(fn=command)
    actions = outcomes.add_subparsers(dest="action", required=True)
    actions.add_parser("releases", help="check served content and list revision intervals from this site's publishes")
    report = actions.add_parser("report", help="measure a cohort or replay its local evidence")
    report.add_argument("--start", required=True, help="inclusive UTC exposure cohort start")
    report.add_argument("--end", required=True, help="exclusive UTC exposure cohort end")
    report.add_argument("--window-days", type=int, required=True, help="allowed time from exposure to outcome")
    report.add_argument("--releases", help="replay a saved site release inventory")
    report.add_argument("--snapshot", help="replay a scoped event export instead of reading PostHog")
    report.add_argument("--save", help="new private directory for the report and its inspectable evidence")
    report.add_argument("--json", action="store_true", help="print count detail when replaying without --save")
