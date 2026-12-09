"""Choose a first action from observed visitor paths and the owner's priorities."""
from __future__ import annotations

import re
from functools import lru_cache
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

from . import search_console
from .health import norm
from .textutil import tokens

QUESTION = "What would you most like your website to help your business achieve?"
FAMILIES = {
    "booking": r"\b(book(?:ing)?s?|reserv(?:e|ations?)|schedule|appointments?|consultations?|calendar|tour[s]?)\b",
    "inquiry": r"\b(quot(?:e|es|ation)|estimates?|inquir(?:e|y|ies)|enquir(?:e|y|ies)|leads?|proposals?|contact)\b",
    "purchase": r"\b(buy|orders?|purchas(?:e|es)|shop|cart|checkout|sales)\b",
    "registration": r"\b(register|registrations?|enroll\w*|sign[ -]?ups?|sign up|join|tickets?)\b",
    "subscription": r"\b(subscri\w+|newsletter|mailing list)\b",
    "donation": r"\b(donat\w+|contribut\w+)\b",
}
GENERAL = set("get more make bring want help visitor customer people website business qualified organic search request now".split())
NEXT = re.compile(r"\b(start|continue|next|availability|available|times|date|apply|submit|send|begin)\b", re.I)


@lru_cache(maxsize=2048)
def families(text):
    return {name for name, pattern in FAMILIES.items() if re.search(pattern, text, re.I)}


@lru_cache(maxsize=2048)
def words(text):
    return set(tokens(text)) - GENERAL


def affinity(goal, text):
    return 2 * len(families(goal) & families(text)) + len(words(goal) & words(text))


def suggestions(site):
    """Prefer a real visitor action over asking an owner to translate SEO categories."""
    choices = {}
    for item in site["actions"]:
        label = item["label"].strip()
        family = families(label)
        if not family or len(label) > 70:
            continue
        key = tuple(sorted(family))
        verb = re.match(r"^(book|reserve|schedule|request|get|ask|shop|buy|join|register|sign|subscribe|donate|order|contact)\b", label, re.I)
        score = (bool(verb), 1 < len(label.split()) <= 7, item["kind"] == "link", item["shared"])
        if key not in choices or score > choices[key][0]:
            choices[key] = (score, label)
    return [label for _, label in sorted(choices.values(), key=lambda x: x[0], reverse=True)][:4]


@dataclass(frozen=True)
class Advice:
    action: str
    where: str
    evidence: str
    why: str
    check: str


def performance_context(cfg, client):
    if not cfg.topics.gsc_enabled:
        return {}, ""
    try:
        result = search_console.performance(
            cfg, client, cfg.audit.gsc_days, ["page"], 250,
            token_fn=lambda config: search_console.gsc_token(config, interactive=False),
        )
    except search_console.DiagnosticError as exc:
        return {}, f"Search traffic is unknown. {exc}"
    counts = {}
    for row in result.rows:
        if row.get("keys"):
            counts[row["keys"][0]] = int(row.get("clicks") or 0)
    if counts:
        return counts, ""
    return counts, f"Search Console is connected. No page traffic rows were returned for the last {cfg.audit.gsc_days} days."


def labels_for(item):
    return f'{item["label"]} {unquote(urlparse(item["target"]).path)}'


def goal_paths(site, goal):
    """Start on a goal-related control, then follow related or neutral next steps within the site."""
    pages = {norm(p["url"]): p for p in site["pages"]}
    best = {}
    scores = []
    for i, item in enumerate(site["actions"]):
        label = labels_for(item)
        score = affinity(goal, label)
        neutral = not families(label) and (bool(NEXT.search(label)) or item["kind"] == "form")
        if not score and neutral and item["region"] == "content":
            page = pages.get(norm(item["source"]), {})
            score = affinity(goal, f'{page.get("heading", "")} {page.get("title", "")} {item.get("context", "")}')
        scores.append((score, neutral))
        if score:
            best[i] = (score, ())

    # Keep at most one incoming path per page at each depth, including on densely cross-linked sites.
    for _ in range(2):
        arrivals = {}
        for i, (score, _) in best.items():
            link = site["actions"][i]
            target = link.get("destination") or link["target"]
            if link["kind"] != "link" or not target or not 200 <= (link["status"] or 0) < 300:
                continue
            target = norm(target)
            if target != norm(link["source"]) and (target not in arrivals or score > arrivals[target][0]):
                arrivals[target] = (score, (link["label"], link["source"]))
        for i, item in enumerate(site["actions"]):
            incoming = arrivals.get(norm(item["source"]))
            score, neutral = scores[i]
            if incoming and item["region"] == "content" and (score or neutral):
                updated = max(score, incoming[0])
                if i not in best or updated >= best[i][0]:
                    best[i] = (updated, incoming[1])
    for i, (score, via) in best.items():
        yield site["actions"][i], score, via


def outcome_count(goal):
    known = families(goal)
    for family, count in (("inquiry", "qualified inquiries"), ("booking", "completed bookings"),
                          ("purchase", "completed purchases"), ("registration", "completed registrations"),
                          ("subscription", "new subscriptions"), ("donation", "completed donations")):
        if family in known:
            return count
    return f'completions of “{goal}”'


def recommend(site, goal, supporting, traffic=None, audits=()):
    traffic = traffic or {}
    count = outcome_count(goal)
    subject = {word for word in words(goal) if not families(word)}
    home = next((p["url"] for p in site["pages"] if norm(p["url"]) == norm(site["site"])), site["site"])
    options = []
    audits_by_url = {norm(record["url"]): record for record in audits}
    for item, match, via in goal_paths(site, goal):
        source, label, target = item["source"], item["label"], item["target"]
        quoted = f'“{label}”'
        clicks = traffic.get(norm(source))
        context = f' Visitors can arrive here through “{via[0]}” on {via[1]}.' if via else ""
        if clicks is not None:
            context += f" Search Console recorded {clicks} clicks to this page in the measured period."
        region = "shared " + item["region"] if item["shared"] else item["region"]
        placement = f'the {region}' if region != "content" else "the page"
        if item["kind"] == "link" and item["status"] in (404, 410):
            strength = 4
            surface = "desktop page" if item["verification"] == "rendered" else "page HTML"
            advice = Advice(
                f"Repair the destination of {quoted} on this page." if region == "content" else f"Repair {quoted} in {placement}.", source,
                f'The {surface} links {quoted} to {target}, which returned HTTP {item["status"]}.' + context,
                "Visitors following this route hit an unavailable page before they can finish.",
                f"Follow {quoted} from this page and confirm the intended next step opens. "
                f"Compare {count} over equal periods before and after the fix.",
            )
        elif item.get("problem"):
            strength = 3
            advice = Advice(
                f"Check {quoted} in {placement} as a first-time visitor.", source,
                item["problem"] + context, "This control may interrupt the next step toward your goal.",
                "Try the path on a phone. If the control prevents progress, correct it and repeat the same check.",
            )
        else:
            strength = 1
            if item["kind"] == "link":
                observation = f'{quoted} links to {target}.'
            else:
                observation = f'The page contains a {item["kind"]} labeled {quoted}.'
            advice = Advice(
                f"Check how far a new visitor can get with {quoted}.", source, observation + context,
                "This is a route toward your goal. The page alone cannot tell us whether visitors finish.",
                f"Follow it on a phone to the final step. Record the first point you cannot proceed. "
                f"If it works, count {count} this week as your baseline.",
            )
        if strength == 1 and item["kind"] == "form":
            required = [field for field in item.get("fields", []) if field["required"] and not field["disabled"]]
            constraints = []
            for field in required:
                if field["options"]:
                    constraints.append(f'{field["label"]} requires one of: {", ".join(field["options"][:8])}')
                elif field["legend"]:
                    constraints.append(f'{field["legend"]} requires {field["label"]}')
            if constraints:
                advice = Advice(
                    f"Check whether a visitor can complete {quoted} with the information they have.", source,
                    ". ".join(constraints) + "." + context,
                    "A visitor who cannot give an applicable answer may be unable to finish the form.",
                    f"Try the form as the intended customer. Make any inapplicable requirement conditional, "
                    f"then verify the path again and compare {count} over equal periods.",
                )
        support = tuple(affinity(s, f"{labels_for(item)} {item.get('title', '')}") for s in supporting)
        # Verified obstacles win over speculative edits. Reach and supporting goals settle comparable choices.
        route = f'{labels_for(item)} {via[0] if via else ""}'
        if item["region"] == "content":
            route += " " + item.get("context", "")
        relevant_offer = bool(subject & words(route))
        rank = (relevant_offer, strength, match, support, clicks or 0, item["shared"], bool(via), item["kind"] == "form")
        options.append((rank, advice))
        record = audits_by_url.get(norm(source))
        if strength == 1 and record:
            for finding in record["findings"]:
                if finding["check"] not in ("title_missing", "description_missing", "low_ctr"):
                    continue
                audit_advice = Advice(
                    "Review how this page appears in search.", source,
                    f'The audit on {record["date"][:10]} recorded: {finding["detail"]}' + context,
                    f"Someone searching for this offering needs to recognize the page before reaching {quoted}.",
                    "Check the current title and description against the offer. If you change them, "
                    f"compare search clicks and {count} over equal periods.",
                )
                options.append(((relevant_offer, 2, *rank[2:]), audit_advice))
                break
    if options:
        return max(options, key=lambda pair: pair[0])[1]
    if not site["pages"]:
        return Advice("Check that a new visitor can open your website.", home,
                      "Autopilot could not read a usable page at this address.",
                      "We need a reachable starting page to see how a visitor could reach your goal.",
                      "Open this address in a private browser window. If it loads, find the first link "
                      "toward your goal and try it. If it fails, check the address and site availability.")
    return Advice(
        f"Check where a first-time visitor can start working toward “{goal}”.", home,
        "The pages checked did not establish a path to this outcome.",
        "Finding the entry point will tell you whether the first improvement belongs on this page or later in the journey.",
        "Open the site on a phone. Find the first link a visitor would choose and follow it. "
        "If you cannot find one, add a link to the relevant next step. Otherwise record where progress stops.",
    )
