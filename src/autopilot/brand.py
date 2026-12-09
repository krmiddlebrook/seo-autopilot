"""Brand DNA: one LLM call over ~10 representative pages, cached as JSON in SQLite."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from .db import DB
from .health import norm
from .llm import LLM, complete_json
from .textutil import clamp_text, truncate_words

BRAND_KEY = "brand_dna"

# A review returns the displayed URL to toggle, or None to accept the displayed sources.
SourceReview = Callable[[list[dict[str, str]], list[dict[str, str]]], str | None]

SYSTEM = "You are a brand strategist and senior SEO editor. You study a website and describe its voice precisely."

PROMPT = """Study these pages from {site} and write its Brand DNA.

{pages}

Return JSON with exactly these keys:
{{
  "business_name": "string",
  "one_liner": "what the business does, for whom, in one sentence",
  "audience": "who reads and buys",
  "location": "service area if local, else empty string",
  "offerings": [{{"name": "product or service", "url": "page URL from above, or empty"}}],
  "tone": "3-6 adjectives",
  "voice_rules": ["concrete writing rules inferred from the copy, e.g. 'second person', 'short paragraphs'"],
  "vocabulary": ["distinctive words and phrases the brand uses"],
  "avoid": ["claims, words or topics to avoid"],
  "cta": "the primary call to action, with its URL if known",
  "themes": ["8 short search phrases (2-4 words) that real people type into Google and this site can credibly own, e.g. \"gutter cleaning cost\", not \"Home maintenance insights\""]
}}"""


def pick_pages(pages: list[dict[str, Any]], n: int = 10) -> list[dict[str, Any]]:
    order = {"home": 0, "about": 1, "money": 2, "page": 3, "post": 4, "utility": 9}
    usable = [p for p in pages if p.get("kind") != "utility" and (p.get("text") or "").strip()]
    usable.sort(key=lambda p: (order.get(p.get("kind", "page"), 5), -len(p.get("text") or "")))
    # keep a mix: at most 4 of any one kind
    picked, per_kind = [], {}
    for p in usable:
        k = p.get("kind", "page")
        if per_kind.get(k, 0) >= 4:
            continue
        per_kind[k] = per_kind.get(k, 0) + 1
        picked.append(p)
        if len(picked) >= n:
            break
    return picked


def source_blocks(pages: list[dict[str, Any]]) -> str:
    return "\n\n".join(
        f"### {p['url']} ({p.get('kind')})\nTitle: {p.get('title')}\n{truncate_words(p.get('text') or '', 350)}"
        for p in pages
    )


def describe_page(page: dict[str, Any]) -> dict[str, str]:
    return {"url": page["url"], "title": page.get("title") or page.get("h1") or "",
            "excerpt": clamp_text(page.get("text") or page.get("description") or "", 160)}


class BrandSources:
    """One crawl snapshot for previewing, changing exclusions, and generating the reviewed draft."""

    def __init__(self, db: DB, site_url: str):
        self.db = db
        self.site_url = site_url
        self.pages = db.pages()
        self.by_url = {norm(p["url"]): p for p in self.pages}
        self.key = f"brand_source_exclusions:{norm(site_url)}"
        self.saved = db.get(self.key, [])
        self.excluded = {norm(url): url for url in self.saved}

    def selected(self) -> list[dict[str, Any]]:
        return pick_pages([p for p in self.pages if norm(p["url"]) not in self.excluded])

    def review_id(self, chosen: list[dict[str, Any]]) -> str:
        # Bind approval to the site, the exclusions, and exactly the page data sent to the model.
        payload = json.dumps([self.site_url, sorted(self.excluded), source_blocks(chosen)])
        return hashlib.sha256(payload.encode()).hexdigest()[:20]

    def excluded_pages(self) -> list[dict[str, str]]:
        return [describe_page(self.by_url.get(key, {"url": url})) for key, url in sorted(self.excluded.items())]

    def change(self, exclude: list[str], restore: list[str]) -> None:
        remove = {norm(url): url for url in exclude}
        add = {norm(url): url for url in restore}
        if remove.keys() & add.keys():
            raise ValueError("Choose either exclude or restore for each URL.")
        for key, url in (remove | add).items():
            if key not in self.by_url and key not in self.excluded:
                raise ValueError(f"Unknown source URL {url}. Copy the full URL from `autopilot onboard --preview`.")
        for key, url in remove.items():
            self.excluded.setdefault(key, self.by_url.get(key, {"url": url})["url"])
        for key in add:
            self.excluded.pop(key, None)

    def save_choices(self) -> None:
        updated = sorted(self.excluded.values())
        if updated != self.saved:
            self.save_if_current(self.key, updated)
            self.saved = updated

    def save_if_current(self, key: str, value: Any) -> None:
        with self.db.conn:
            self.db.conn.execute("BEGIN IMMEDIATE")
            if self.db.get(self.key, []) != self.saved:
                raise RuntimeError("Source choices changed during onboarding. Run `autopilot onboard --preview` again.")
            self.db.set(key, value)

    def confirm(self, review: SourceReview | None = None, approval: str | None = None) -> list[dict[str, Any]]:
        chosen = self.selected()
        while review and (chosen or self.excluded):
            url = review([describe_page(p) for p in chosen], self.excluded_pages())
            if url is None:
                self.save_choices()
                break
            if norm(url) in self.excluded:
                self.change([], [url])
            else:
                self.change([url], [])
            chosen = self.selected()
        if approval is not None and approval != self.review_id(chosen):
            raise ValueError("The reviewed sources do not match. Run `autopilot onboard --preview` and review again.")
        if not chosen and self.excluded:
            raise RuntimeError("No usable Brand DNA sources. Run `autopilot onboard --review` to restore a page, "
                               "or use `autopilot onboard --preview --restore URL`.")
        if not chosen:
            raise RuntimeError("No crawlable page text found. Check the site URL and run `autopilot crawl`.")
        return chosen


def build_brand_dna(llm: LLM, site_url: str, pages: list[dict[str, Any]]) -> dict[str, Any]:
    return generate_brand_dna(llm, site_url, pick_pages(pages))


def generate_brand_dna(llm: LLM, site_url: str, chosen: list[dict[str, Any]]) -> dict[str, Any]:
    if not chosen:
        raise RuntimeError("No crawlable page text found; run `autopilot crawl` and check the site URL")
    dna = complete_json(llm, SYSTEM, PROMPT.format(site=site_url, pages=source_blocks(chosen)))
    if not isinstance(dna, dict):
        raise RuntimeError("Brand DNA must be a JSON object")
    dna.setdefault("themes", [])
    dna.setdefault("offerings", [])
    dna["themes"] = [str(t) for t in dna["themes"]][:8]
    return dna


def load_brand(db: DB) -> dict[str, Any]:
    dna = db.get(BRAND_KEY)
    if not dna:
        raise RuntimeError("No Brand DNA yet. Run `autopilot onboard` first.")
    return dna


def brand_brief(dna: dict[str, Any]) -> str:
    """Compact Brand DNA block reused in every writing prompt."""
    offerings = ", ".join(o.get("name", "") for o in dna.get("offerings", []) if isinstance(o, dict))
    lines = [
        f"Business: {dna.get('business_name', '')}. {dna.get('one_liner', '')}",
        f"Audience: {dna.get('audience', '')}",
        f"Location: {dna.get('location', '')}" if dna.get("location") else "",
        f"Offerings: {offerings}" if offerings else "",
        f"Tone: {dna.get('tone', '')}",
        "Voice rules: " + "; ".join(dna.get("voice_rules", [])),
        "Use vocabulary like: " + ", ".join(dna.get("vocabulary", [])[:12]),
        "Avoid: " + "; ".join(dna.get("avoid", [])),
        f"Primary CTA: {dna.get('cta', '')}",
    ]
    return "\n".join(line for line in lines if line and not line.endswith(": "))
