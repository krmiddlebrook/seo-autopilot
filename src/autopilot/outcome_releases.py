"""Keep publication receipts and bound revision attribution by positive public page checks."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree, html

from .textutil import visible_text
from .db import DB
from .health import norm, same_site
from .render import to_html


def _text(node):
    return visible_text(" ".join(node.itertext()))


def _links(node, url):
    return sorted({(_text(link), urljoin(url, link.get("href"))) for link in node.xpath(".//a[@href]")})


def record(db: DB, site, kind, row, url, submitted):
    """A public-status receipt creates a candidate. Only a matching served page starts an interval."""
    if not url or not same_site(url, site) or urlsplit(url).scheme not in {"http", "https"}:
        return
    if kind == "article":
        body = row.get("html") or to_html(row.get("markdown") or "")
        title = row.get("h1")
        title_field, description = "h1", None
    else:
        body = row.get("new_body") or ""
        if row.get("body_format") == "markdown":
            body = to_html(body)
        title = row.get("new_title") if row.get("new_title") != row.get("old_title") else None
        title_field = "title"
        description = row.get("new_description") if row.get("new_description") != row.get("old_description") else None
    doc = html.fragment_fromstring(body, create_parent=True)
    expected = json.dumps({"body": _text(doc), "links": _links(doc, url), "title": title,
                           "title_field": title_field, "description": description}, sort_keys=True)
    revision = hashlib.sha256(expected.encode()).hexdigest()
    db.conn.execute(
        "INSERT OR IGNORE INTO outcome_releases(site,item,url,revision,submitted,expected) VALUES (?,?,?,?,?,?)",
        (norm(site), f"{kind}:{row['id']}", norm(url), revision, submitted, expected),
    )


def _backfill(cfg, db):
    with db.transaction():
        receipts = {row[0] for row in db.conn.execute("SELECT item FROM outcome_releases WHERE site=?", (norm(cfg.site.url),))}
        for article in db.articles("published"):
            if (article["published_at"] and article["publish_status"] in {"publish", "published"}
                    and f"article:{article['id']}" not in receipts):
                record(db, cfg.site.url, "article", article, article["remote_url"], article["published_at"])
        for refresh in db.refreshes("applied"):
            if refresh["applied_at"] and not refresh["error"] and f"refresh:{refresh['id']}" not in receipts:
                record(db, cfg.site.url, "refresh", refresh, refresh["target_url"], refresh["applied_at"])


def _matches(doc, expected, url):
    blocks = doc.xpath("//article|//main|//body")
    if expected["title"] and visible_text(expected["title"]) not in {
        _text(node) for node in doc.xpath("//" + expected["title_field"])
    }:
        return False
    if expected["description"] is not None and visible_text(expected["description"]) not in {
        visible_text(value) for value in doc.xpath('//meta[@name="description"]/@content')
    }:
        return False
    for block in blocks:
        if expected["body"] and expected["body"] in _text(block):
            if set(map(tuple, expected["links"])).issubset(_links(block, url)):
                return True
    return False


def verify_releases(cfg, db, client, only_url=None):
    """A single read per URL. A failed read never extends the confirmed interval."""
    if only_url is None:
        _backfill(cfg, db)
    sql = "SELECT * FROM outcome_releases WHERE site=?"
    params = [norm(cfg.site.url)]
    if only_url:
        sql += " AND url=?"
        params.append(norm(only_url))
    by_url = {}
    for row in db.conn.execute(sql, params):
        by_url.setdefault(row["url"], []).append(row)
    for url, rows in by_url.items():
        started = datetime.now(timezone.utc).isoformat()
        try:
            response = client.get(url, timeout=5, headers={"DNT": "1"})
            if response.status_code in {404, 410} or (response.is_success and norm(str(response.url)) != url):
                doc = html.document_fromstring("<body></body>")
            elif response.status_code == 200:
                doc = html.document_fromstring(response.text)
            else:
                continue
            for hidden in doc.xpath("//script|//style|//noscript|//template|//*[@hidden]|//*[@aria-hidden='true']"):
                hidden.drop_tree()
        except (httpx.HTTPError, etree.ParserError, ValueError):
            continue
        matched = {}
        for row in rows:
            expected = json.loads(row["expected"])
            if _matches(doc, expected, url):
                matched[row["seq"]] = expected
        # An appended section also contains the earlier body. Only the more
        # specific body, or a verified metadata change on that body, distinguishes it.
        matches = set(matched)
        for key, candidate in matched.items():
            for other in matched.values():
                fuller_body = candidate["body"] != other["body"] and candidate["body"] in other["body"]
                changed_meta = (candidate["body"] == other["body"] and other["title_field"] == "title"
                                and (other["title"] or other["description"] is not None)
                                and candidate["title_field"] == "h1")
                if fuller_body or changed_meta:
                    matches.discard(key)
        checked = datetime.now(timezone.utc).isoformat()
        with db.transaction():
            for row in rows:
                current = db.conn.execute("SELECT * FROM outcome_releases WHERE seq=?", (row["seq"],)).fetchone()
                if current["checked_at"] and current["checked_at"] >= started:
                    continue
                intervals = json.loads(current["intervals"])
                if matches == {row["seq"]}:
                    if current["state"] == "verified":
                        intervals[-1][1] = checked
                    else:
                        intervals.append([checked, checked])
                    state = "verified"
                else:
                    state = "changed" if intervals else "unverified"
                db.conn.execute("UPDATE outcome_releases SET state=?,checked_at=?,intervals=? WHERE seq=?",
                                (state, checked, json.dumps(intervals), row["seq"]))


def inventory(db, site):
    result = []
    for row in db.conn.execute("SELECT * FROM outcome_releases WHERE site=? ORDER BY seq", (norm(site),)):
        intervals = json.loads(row["intervals"])
        for index, (start, last) in enumerate(intervals or [[None, None]]):
            end = (datetime.fromisoformat(last) + timedelta(microseconds=1)).isoformat() if last else None
            item = row["item"] if index == 0 else f"{row['item']}@{start}"
            result.append({"id": item, "url": row["url"], "revision": row["revision"], "effective_at": start,
                           "end_at": end, "bounds_from_checks": True, "proof": {"kind": "public page content and links", "state": row["state"],
                           "submitted": row["submitted"], "last_match": last, "checked_at": row["checked_at"]}})
    return result
