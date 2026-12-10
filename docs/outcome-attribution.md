# Trace a release to a later outcome

Choose the investment decision and the valuable action before reading the counts. Set a time limit per encounter. For example, allow a day for starting a session or seven days for submitting an inquiry. The exposure cohort has a separate start and end.

## Run a report

For an instrumented site, use the same config and database as the normal publish command. The PostHog reader uses the site's existing anonymous pageviews and configured business events. It scopes records to the production environment, host and configured site property, checks the native QA flag, and exports scoped aliases. The site controls consent. Keep the resulting event files in the private site output directory.

```sh
uv run autopilot --config /path/to/site/autopilot.toml outcomes releases
uv run autopilot --config /path/to/site/autopilot.toml outcomes report \
  --start 2026-11-10T00:00:00Z --end 2026-12-02T00:00:00Z --window-days 7
```

The command prints the path to `report.md`. Open it and follow the links to the release receipts, event records and count detail. Search `events.json` for an exposure or outcome ID in `report.json` to inspect its timestamp and scoped browser alias. Rerun with a later observation cutoff to pick up late arrivals. The snapshot saved with the original report remains available for replay.

### Release history

Ordinary article publication and approved refreshes save the revision's expected body and links in the site database. The publisher checks the public page with Do Not Track. A local file write, rejected Git push, draft or scheduled update alone cannot start a verified interval. The report and `outcomes releases` recheck the live URL, including deployments that finished after the publisher returned. The next supported article uses the same pageview and outcome as its siblings.

Each interval runs from the first to the most recent matching public check. Counts assume continuity of the served version between those checks. A changed page or ambiguous revision closes eligibility at its last match. Caches, experiments, temporary rollbacks and client-only rendering can need independent deployment or per-view evidence. The receipt time alone cannot resolve them. Older databases are discovered on the next check. For a historical cohort, supply a release inventory backed by dated crawls and deployment history. Keep that evidence alongside the source export.

### Counts and gaps

- An encounter is an eligible event for a release's site, path and effective interval. Distinct anonymous browser IDs approximate people. A browser can encounter several releases.
- A business event must occur strictly after the exposure and within the allowed elapsed time. A later encounter on another included release can take the credit, including during follow-up. An actor receives at most one credited outcome in the cohort. Unique event IDs and optional business outcome IDs handle delivery retries.
- Include every competing item in the decision's inventory. Outcomes may originate elsewhere on the same site. The model describes an association among the included releases. It does not estimate sales, cross-device outcomes or incremental lift.
- A closed, observed cohort with no outcomes can report zero. A source or identity gap leaves the final count unknown. An open follow-up leaves it pending. A rate requires a nonzero observed denominator. Totals observed so far are shown separately.
- Source delivery checks establish that a signal exists. Short outages, unmarked automation and anonymous identity resets can still affect a cohort. A known gap belongs in `missing_signals` on the source export.

### Replay the synthetic example

```sh
uv run autopilot outcomes report --releases tests/fixtures/outcomes/releases.json --snapshot tests/fixtures/outcomes/records.json \
  --start 2026-11-10T00:00:00Z --end 2026-11-12T00:00:00Z --window-days 7 --json
```

Use `--save NEW_DIRECTORY` to write an inspectable report. A replay with both input files needs no site credentials. Each source export contains `site`, `source`, inclusive `coverage_start`, exclusive `coverage_end`, `complete`, `exposure_events`, `outcome_events` and `events`. Rows carry an opaque `id`, UTC `at`, site-local `actor` and event `name`. Exposure rows also carry the URL. Server-side outcomes can omit it. `complete` attests the bounded export and signal coverage for eligible browsers. Exports can declare `scope.paths`, `missing_signals`, `excluded_tags`, per-row `consent` and `tags`. Each release has a stable item ID, URL, revision and verified interval.
