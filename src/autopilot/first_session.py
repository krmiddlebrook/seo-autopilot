"""The founder's terminal experience, including the non-interactive agent handoff."""
from __future__ import annotations

import json
import shlex
import webbrowser
from urllib.parse import urlparse

from . import founder, visitor_paths
from .onboarding_files import SiteFiles, read, write
from .health import norm


def prompt(message):
    try:
        return input(message).strip()
    except (KeyboardInterrupt, EOFError):
        return None


def choose(options, supporting=False):
    if supporting:
        print("\nWhich outcomes should support your primary goal? Most important first.")
    else:
        print(f"\n{founder.QUESTION}")
    for i, option in enumerate(options, 1):
        print(f"  {i}. {option}")
    while True:
        if supporting:
            answer = prompt("Enter up to three numbers or outcomes, separated by commas (Enter clears them): ")
        else:
            answer = prompt("Choose a number or write your own outcome: ")
        if answer is None:
            return None
        pieces = answer.split(",") if supporting else [answer]
        values = []
        for piece in pieces:
            value = piece.strip()
            if value.isdecimal():
                index = int(value)
                if not 1 <= index <= len(options):
                    break
                value = options[index - 1]
            if value and value not in values:
                values.append(value)
        else:
            if (supporting and len(values) <= 3) or (not supporting and len(values) == 1):
                return values
        print("Choose a listed number or write an outcome.")


def run(ctx, args, interactive):
    site_url = ctx.cfg.site.url
    files = SiteFiles(ctx.cfg, ctx.db)
    saved = files.priorities()
    if getattr(args, "show", False):
        evidence = read(files.evidence_file)
        if not evidence:
            raise ValueError("Run `autopilot start` to collect this site's first observations.")
    else:
        print(f"Looking at the visitor paths on {site_url} …", flush=True)
        traffic, traffic_note = founder.performance_context(ctx.cfg, ctx.client)
        landings = sorted(traffic, key=traffic.get, reverse=True)[:5]
        site = visitor_paths.collect(ctx.cfg, ctx.db, ctx.client, landing_pages=landings)
        latest = {norm(record["url"]): record for record in ctx.db.audits()}
        page_urls = {norm(p["url"]) for p in site["pages"]}
        audits = [{"url": record["url"], "date": record["created_at"], "findings": json.loads(record["findings"])}
                  for url, record in latest.items() if record["status"] == "open" and url in page_urls]
        start, end = founder.search_console.query_period(ctx.cfg.audit.gsc_days)
        conversions = [row for row in ctx.db.conversions(start)
                       if row["date"] <= end and norm(row["url"]) in page_urls]
        evidence = {"site": site, "search_clicks": {norm(url): count for url, count in traffic.items() if norm(url) in page_urls},
                    "search_note": traffic_note,
                    "performance_period": [start, end] if traffic or conversions else [],
                    "recorded_conversions": conversions, "open_audits": audits}
        write(files.evidence_file, evidence)
    site = evidence["site"]
    choices = founder.suggestions(site) or ["Get more qualified inquiries", "Book more appointments", "Sell more products"]
    primary = getattr(args, "goal", None)
    supporting = getattr(args, "support", None)
    command = ["autopilot"]
    if args.config != "autopilot.toml":
        command.extend(["--config", str(args.config)])
    command.append("start")
    if primary is None and not saved:
        if interactive:
            answer = choose(choices)
            if not answer:
                return
            primary = answer[0]
        else:
            print(founder.QUESTION)
            print("\n".join(f"  {label}" for label in choices))
            print(f"Site evidence: {files.evidence_file}")
            print(f"Use your own wording or a suggestion: {shlex.join(command + ['--show', '--goal', choices[0]])}")
            return
    if primary is not None or supporting is not None:
        primary = primary if primary is not None else saved["primary"]
        if supporting is None:
            supporting = saved["supporting"] if saved else []
        saved = files.save_priorities(saved, primary, supporting)

    while True:
        primary, supporting = saved["primary"], saved["supporting"]
        fallback = founder.recommend(site, primary, supporting, evidence["search_clicks"], evidence["open_audits"])
        advice, draft = files.render(evidence, saved, fallback)
        print(f"\nPrimary goal: {primary}")
        if supporting:
            print("Supporting goals (in order): " + " · ".join(supporting))
        print(f"\nDo this first: {advice.action}\nWhere: {advice.where}\n"
              f"Observed: {advice.evidence}\nWhy first: {advice.why}\nCheck the result: {advice.check}")
        if evidence["search_note"]:
            print(evidence["search_note"])
        if not interactive:
            print(f"Site evidence: {files.evidence_file}\nPriorities: {files.priority_file}\nEditable first action: {draft}")
            print(f"Read {files.directory / 'BRIEF.md'} and edit the draft in place. Show your changes with {shlex.join(command)} --show.")
            print(f"Change priorities: {shlex.join(command)} --goal 'Your outcome' "
                  "[--support 'Next priority' ...]. Use --clear-support to remove supporting goals.")
            return
        failed_link = next((item["target"] for item in site["actions"]
                            if item["source"] == advice.where and item["status"] in (404, 410)
                            and item["target"] in advice.evidence), None)
        verify = "   [T] Test the reported link" if failed_link else ""
        action = prompt(f"\n[O] Open the page{verify}   [G] Change primary goal   "
                        "[S] Rank supporting goals   [Enter] Finish: ")
        if not action or action.lower() in ("q", "quit", "finish"):
            return
        if action.lower() in ("o", "open") or (failed_link and action.lower() in ("t", "test")):
            url = failed_link if action.lower() in ("t", "test") else advice.where
            if urlparse(url).scheme in ("http", "https") and not webbrowser.open(url):
                print(f"Open {url} in your browser.")
        elif action.lower() in ("g", "goal"):
            answer = choose(list(dict.fromkeys([*choices, *supporting, primary])))
            if answer:
                saved = files.save_priorities(saved, answer[0], supporting)
        elif action.lower() in ("s", "support"):
            options = [o for o in dict.fromkeys([*supporting, *choices]) if o.casefold() != primary.casefold()]
            answer = choose(options, supporting=True)
            if answer is not None:
                saved = files.save_priorities(saved, primary, answer)
        else:
            print("Choose a displayed letter or press Enter to finish.")
