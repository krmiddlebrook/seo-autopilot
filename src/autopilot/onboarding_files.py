"""Local handoff between the terminal, the founder, and any filesystem-capable harness."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, fields
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlparse

from .founder import Advice
from .health import norm


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Fix the invalid JSON in {path}.") from exc


def write(path, value):
    data = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def fingerprint(value):
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def priorities(primary, supporting):
    if not isinstance(primary, str) or not primary.strip():
        raise ValueError("Enter a primary outcome.")
    if not isinstance(supporting, list) or any(not isinstance(value, str) for value in supporting):
        raise ValueError("Supporting outcomes must be a list of text values.")
    primary = primary.strip()
    ordered = []
    seen = {primary.casefold()}
    for value in supporting:
        value = value.strip()
        if value and value.casefold() not in seen:
            ordered.append(value)
            seen.add(value.casefold())
    if len(ordered) > 3:
        raise ValueError("Choose up to three supporting outcomes, most important first.")
    return {"primary": primary, "supporting": ordered}


class SiteFiles:
    def __init__(self, cfg, db):
        self.db = db
        site = norm(cfg.site.url)
        self.directory = cfg.output_dir / "onboarding" / f"{urlparse(site).hostname}-{fingerprint(site)[:8]}"
        self.directory.mkdir(parents=True, exist_ok=True)
        brief = self.directory / "BRIEF.md"
        if not brief.exists():
            brief.write_bytes(Path(__file__).with_name("onboarding_brief.md").read_bytes())
        self.priority_file = self.directory / "priorities.json"
        self.evidence_file = self.directory / "evidence.json"
        if not self.priority_file.exists():
            with db.conn:
                db.conn.execute("BEGIN IMMEDIATE")
                earlier = db.get("founder_priorities:" + site)
                if earlier and not self.priority_file.exists():
                    write(self.priority_file, priorities(earlier["primary"], earlier.get("supporting", [])))

    def priorities(self):
        value = read(self.priority_file)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError(f"Expected primary and supporting outcomes in {self.priority_file}.")
        return priorities(value.get("primary"), value.get("supporting", []))

    def save_priorities(self, previous, primary, supporting):
        db = self.db
        updated = priorities(primary, supporting)
        with db.conn:
            db.conn.execute("BEGIN IMMEDIATE")
            if self.priorities() != previous:
                raise ValueError("Priorities changed during this session. Reopen Autopilot to see them.")
            write(self.priority_file, updated)
        return updated

    def render(self, evidence, saved, fallback):
        # An edited draft belongs to the precise evidence and ordered goals it was written for.
        revision = fingerprint([evidence, saved])
        draft_dir = self.directory / "drafts" / revision
        draft_dir.mkdir(parents=True, exist_ok=True)
        draft = draft_dir / "first-action.json"
        with self.db.conn:
            self.db.conn.execute("BEGIN IMMEDIATE")
            if not draft.exists():
                write(draft, asdict(fallback))
        result = read(draft)
        names = [f.name for f in fields(Advice)]
        if not isinstance(result, dict) or not all(isinstance(result.get(k), str) and result[k].strip() for k in names):
            raise ValueError(f"Use nonempty action, where, evidence, why and check fields in {draft}.")
        site = evidence["site"]
        allowed = {p["url"] for p in site["pages"]} | {site["site"]}
        if result["where"] not in allowed:
            raise ValueError(f"Use a source page from evidence.json for the where field in {draft}.")
        return Advice(**{k: result[k] for k in names}), draft
